# -*- coding: utf-8 -*-
from __future__ import annotations
import json
import shutil
import os
import re
import queue
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from tool_paths import TOOL_DIR, catalog_path, find_project_root, raw_bundles_dir, runtime_dir, script_path
from parallel_utils import IO_WORKERS, CPU_WORKERS
from catalog_asset_tool import DEFAULT_CATALOG_URL, parse_catalog_url, build_catalog_records, character_bundle_names
from resource_table_store import save_resource_tables, load_table_payload, ADDED_JSON as ADDED_TABLE_JSON
import net_fetch
import catalog_probe

APP_TITLE = 'Dot 离线资源维护器'
CONFIG_PATH = TOOL_DIR / 'settings.json'
REPORT_DIR = TOOL_DIR / 'reports'
CDN_GUIDE = (
    '粘贴完整 catalog_1.bin 下载地址后会自动识别版本和 Bundle 基础地址。\n'
    '资源表下载使用该地址对应的 /aa/ 目录，不要求手动拆分版本号。'
)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        # Adaptive window: use most of the screen without exceeding a comfortable desktop size.
        # Functional tabs are scrollable, so smaller/laptop displays still expose every action.
        sw=max(640,self.winfo_screenwidth()); sh=max(480,self.winfo_screenheight())
        ww=min(1360,max(640,int(sw*0.92))); wh=min(960,max(480,int(sh*0.90)))
        x=max(0,(sw-ww)//2); y=max(0,(sh-wh)//2)
        self.geometry(f'{ww}x{wh}+{x}+{y}')
        self.minsize(640, 480)
        self.proc=None
        self.log_queue=queue.Queue()
        self.running=False
        self.config_data=self._load_config()
        detected=find_project_root(TOOL_DIR)
        configured_project=str(self.config_data.get('project_root') or '').strip()
        if configured_project and Path(configured_project).expanduser().exists():
            initial_project=configured_project
        elif (detected/'data_r18_all').is_dir():
            initial_project=str(detected)
        else:
            initial_project=''
        self.project_var=tk.StringVar(value=initial_project)
        cat_cfg=self.config_data.get('catalog') or str(catalog_path())
        cat_candidate=Path(cat_cfg).expanduser()
        if not cat_candidate.is_absolute(): cat_candidate=TOOL_DIR/cat_candidate
        if not cat_candidate.is_file(): cat_candidate=catalog_path()
        self.catalog_var=tk.StringVar(value=str(cat_candidate.resolve()))
        self.catalog_url_var=tk.StringVar(value=self.config_data.get('catalog_url') or DEFAULT_CATALOG_URL)
        parsed_initial={}
        try: parsed_initial=parse_catalog_url(self.catalog_url_var.get())
        except Exception: parsed_initial={}
        version_initial=(parsed_initial.get('version') if parsed_initial.get('version','').isdigit() else '') or self.config_data.get('cdn_version','')
        self.version_var=tk.StringVar(value=version_initial)
        self.catalog_url_status_var=tk.StringVar(value=(f"已识别版本 {version_initial}，Bundle 地址：{parsed_initial.get('base_url','')}" if parsed_initial else '请输入完整的 catalog_1.bin 下载地址。'))
        self.catalog_base_url=parsed_initial.get('base_url','')
        # 版本探测：起点默认当前版本，结束留空＝起点+跨度。版本号稀疏，
        # 所以要探一段并取最大命中，范围允许手动改。
        self.probe_start_var=tk.StringVar(value=version_initial if str(version_initial).isdigit() else '')
        self.probe_end_var=tk.StringVar(value='')
        try: _probe_span=int(self.config_data.get('probe_span',100) or 100)
        except Exception: _probe_span=100
        self.probe_span_var=tk.IntVar(value=max(10,min(2000,_probe_span)))
        try: _probe_segments=int(self.config_data.get('probe_segments',3) or 3)
        except Exception: _probe_segments=3
        self.probe_segments_var=tk.IntVar(value=max(1,min(8,_probe_segments)))
        self.asset_library_var=tk.StringVar(value=self.config_data.get('asset_library_root') or str(TOOL_DIR/'catalog_asset_library'))
        self.raw_bundle_root_var=tk.StringVar(value=self.config_data.get('raw_bundle_root') or str(TOOL_DIR/'raw_bundles'))
        self.resource_table_root_var=tk.StringVar(value=self.config_data.get('resource_table_root') or str(TOOL_DIR/'resource_tables'))
        self.extract_original_var=tk.BooleanVar(value=bool(self.config_data.get('extract_after_download', True)))
        self.include_common_var=tk.BooleanVar(value=bool(self.config_data.get('include_common_resources', True)))
        self.proxy_var=tk.StringVar(value=str(self.config_data.get('proxy') or ''))
        self.net_status_var=tk.StringVar(value='')
        try:
            net_fetch.set_proxy(self.proxy_var.get().strip() or None)
        except Exception:
            pass
        try: configured_workers=int(self.config_data.get('download_workers', IO_WORKERS) or IO_WORKERS)
        except Exception: configured_workers=IO_WORKERS
        self.download_workers_var=tk.IntVar(value=max(1,min(64,configured_workers)))
        try: red_blue_max=int(self.config_data.get('l2d_red_blue_max',25) or 25)
        except Exception: red_blue_max=25
        self.l2d_red_blue_max_var=tk.IntVar(value=max(0,min(40,red_blue_max)))
        try: red_green_max=int(self.config_data.get('l2d_red_green_max',48) or 48)
        except Exception: red_green_max=48
        self.l2d_red_green_max_var=tk.IntVar(value=max(0,min(64,red_green_max)))
        self.resource_selected_names=set()
        self._rendering_resource_tree=False
        self.job_workspace='player'
        self.resource_table_summary_var=tk.StringVar(value='资源表尚未保存。')
        self.resource_query_var=tk.StringVar(value='')
        self.resource_kind_var=tk.StringVar(value='全部类型')
        self.resource_scope_var=tk.StringVar(value='全部范围')
        self.resource_character_var=tk.StringVar(value='')
        self.resource_character_filter_var=tk.StringVar(value='')
        self.resource_extract_var=tk.StringVar(value='全部')
        self.character_extract_var=tk.StringVar(value='输入 9 位人物特征 ID 后可直接获取并提取该人物。')
        self.extracted_character_ids=set()
        self.resource_status_var=tk.StringVar(value='资源表尚未载入。')
        self.resource_records=[]
        self.resource_filtered_records=[]
        # Delta view: the added-resource table of the last Catalog update is
        # swapped into the table so new characters/portraits can be checked at a glance.
        self.added_records=[]
        self.added_meta={}
        self._viewing_added=False
        self.resource_iid_to_record={}
        self.resource_render_index=0
        self.resource_render_generation=0
        self.resource_page_index=0
        self.resource_page_size=500
        self.resource_page_records=[]
        self.resource_page_var=tk.StringVar(value='第 1 / 1 页')
        self.resource_filter_job=None
        self.resource_render_after=None
        self.auto_index_var=tk.BooleanVar(value=bool(self.config_data.get('auto_update_index', True)))
        self.audit_summary_var=tk.StringVar(value='尚未执行资源检查。')
        self.latest_audit_path=REPORT_DIR/'resource_audit_latest.json'
        self.full_story_summary_var=tk.StringVar(value='尚未扫描 Catalog 全量剧情映射。')
        self.status_var=tk.StringVar(value='就绪')
        self.progress_stage_var=tk.StringVar(value='等待任务')
        self.progress_detail_var=tk.StringVar(value='尚未开始')
        self.progress_percent_var=tk.StringVar(value='0%')
        self.progress_value=tk.DoubleVar(value=0.0)
        self._style(); self._ui(); self.catalog_url_var.trace_add('write', self._catalog_url_changed); self._drain_after_id=self.after(80,self._drain); self._audit_after_id=self.after(140,self._load_cached_audit_summary)
        self.protocol('WM_DELETE_WINDOW',self._close)
        self._startup_resource_load_id=self.after(450, self._load_resource_table_on_startup)

    def _load_config(self):
        try: return json.loads(CONFIG_PATH.read_text(encoding='utf-8-sig'))
        except Exception: return {}

    def _save_config(self):
        data={
            'project_root':self.project_var.get().strip(),
            'catalog':self.catalog_var.get().strip(),
            'cdn_version':self.version_var.get().strip(),
            'catalog_url':self.catalog_url_var.get().strip(),
            'catalog_base_url':self.catalog_base_url,
            'asset_library_root':self.asset_library_var.get().strip(),
            'raw_bundle_root':self.raw_bundle_root_var.get().strip(),
            'resource_table_root':self.resource_table_root_var.get().strip(),
            'extract_after_download':bool(self.extract_original_var.get()),
            'include_common_resources':bool(self.include_common_var.get()),
            'download_workers':self._io_workers(),
            'l2d_red_blue_max':max(0,min(40,int(self.l2d_red_blue_max_var.get()))),
            'l2d_red_green_max':max(0,min(64,int(self.l2d_red_green_max_var.get()))),
            'auto_update_index':bool(self.auto_index_var.get()),
            'proxy':self.proxy_var.get().strip(),
            'probe_span':max(10,min(2000,int(self.probe_span_var.get() or 100))),
            'probe_segments':max(1,min(8,int(self.probe_segments_var.get() or 3))),
        }
        try: CONFIG_PATH.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
        except Exception: pass

    def _style(self):
        """Modern dark desktop theme: restrained slate surfaces, teal accents and clearer hierarchy."""
        self.configure(bg='#0b1020')
        st = ttk.Style(self)
        try:
            st.theme_use('clam')
        except Exception:
            pass

        bg = '#0b1020'
        card = '#121c2e'
        elevated = '#18263b'
        field = '#0a1425'
        fg = '#e8eef8'
        muted = '#94a6bf'
        accent = '#38bdf8'
        accent_hover = '#67d3ff'
        border = '#26364e'
        selected = '#164e63'

        st.configure('Root.TFrame', background=bg)
        st.configure('Card.TFrame', background=card, relief='flat')
        st.configure('TLabel', background=bg, foreground=fg, font=('Microsoft YaHei UI', 10))
        st.configure('Card.TLabel', background=card, foreground=fg, font=('Microsoft YaHei UI', 10))
        st.configure('Muted.TLabel', background=bg, foreground=muted, font=('Microsoft YaHei UI', 9))
        st.configure('CardMuted.TLabel', background=card, foreground=muted, font=('Microsoft YaHei UI', 9))
        st.configure('Title.TLabel', background=bg, foreground='#f8fbff', font=('Microsoft YaHei UI', 21, 'bold'))
        st.configure('Section.TLabel', background=card, foreground='#f5f9ff', font=('Microsoft YaHei UI', 11, 'bold'))

        st.configure('TButton', font=('Microsoft YaHei UI', 9), padding=(12, 8), background=elevated,
                     foreground=fg, borderwidth=1, relief='flat', focuscolor=accent)
        st.map('TButton', background=[('disabled', '#172235'), ('pressed', '#20344d'), ('active', '#223650')],
               foreground=[('disabled', '#64748b'), ('active', '#ffffff')],
               bordercolor=[('focus', accent), ('active', '#3b5878')])
        st.configure('Accent.TButton', font=('Microsoft YaHei UI', 9, 'bold'), padding=(14, 9),
                     background='#0e7490', foreground='#ffffff', borderwidth=0, relief='flat')
        st.map('Accent.TButton', background=[('disabled', '#26394b'), ('pressed', '#155e75'), ('active', '#0891b2')],
               foreground=[('disabled', '#8ca0b6'), ('active', '#ffffff')])
        st.configure('Danger.TButton', font=('Microsoft YaHei UI', 9, 'bold'), padding=(13, 8),
                     background='#7f1d3a', foreground='#fff1f2', borderwidth=0)
        st.map('Danger.TButton', background=[('pressed', '#881337'), ('active', '#9f1239')])

        st.configure('TEntry', fieldbackground=field, foreground=fg, insertcolor='#ffffff', padding=(8, 7),
                     bordercolor=border, lightcolor=border, darkcolor=border, relief='flat')
        st.map('TEntry', bordercolor=[('focus', accent)], lightcolor=[('focus', accent)], darkcolor=[('focus', accent)])
        st.configure('TCombobox', fieldbackground=field, background=elevated, foreground=fg,
                     arrowcolor=accent, padding=(8, 6), bordercolor=border, lightcolor=border, darkcolor=border)
        st.map('TCombobox', fieldbackground=[('readonly', field), ('focus', field)],
               foreground=[('readonly', fg)], background=[('active', '#223650')],
               selectbackground=[('readonly', selected)], selectforeground=[('readonly', '#ffffff')])
        st.configure('TSpinbox', fieldbackground=field, foreground=fg, insertcolor='#ffffff',
                     arrowcolor=accent, padding=(7, 5), bordercolor=border)
        st.configure('TCheckbutton', background=card, foreground=fg, font=('Microsoft YaHei UI', 10), padding=(2, 4))
        st.map('TCheckbutton', background=[('active', card)], foreground=[('disabled', '#64748b'), ('active', '#ffffff')])

        st.configure('TNotebook', background=bg, borderwidth=0, tabmargins=(2, 6, 2, 0))
        st.configure('TNotebook.Tab', font=('Microsoft YaHei UI', 10, 'bold'), padding=(17, 10),
                     background='#111b2c', foreground=muted, borderwidth=0)
        st.map('TNotebook.Tab', background=[('selected', '#164e63'), ('active', elevated)],
               foreground=[('selected', '#f0fdff'), ('active', fg)], expand=[('selected', (1, 1, 1, 0))])
        st.configure('TLabelframe', background=card, foreground=fg, bordercolor=border, relief='solid', borderwidth=1)
        st.configure('TLabelframe.Label', background=card, foreground='#d9f5ff', font=('Microsoft YaHei UI', 10, 'bold'))

        st.configure('Treeview', background=field, fieldbackground=field, foreground=fg,
                     rowheight=30, borderwidth=0, relief='flat', font=('Microsoft YaHei UI', 9))
        st.map('Treeview', background=[('selected', selected)], foreground=[('selected', '#ffffff')])
        st.configure('Treeview.Heading', background='#1b2a40', foreground='#dce8f7',
                     font=('Microsoft YaHei UI', 9, 'bold'), padding=(9, 9), relief='flat', borderwidth=0)
        st.map('Treeview.Heading', background=[('active', '#263c56')], foreground=[('active', '#ffffff')])
        st.configure('TScrollbar', background='#1b2a40', troughcolor=bg, bordercolor=bg,
                     arrowcolor=muted, relief='flat')
        st.map('TScrollbar', background=[('active', '#36516f'), ('pressed', '#0e7490')])
        st.configure('TProgressbar', troughcolor='#202e43', background=accent, bordercolor='#202e43',
                     lightcolor=accent, darkcolor=accent, thickness=8)

    def _ui(self):
        outer=ttk.Frame(self,style='Root.TFrame',padding=16); outer.pack(fill='both',expand=True)
        head=ttk.Frame(outer,style='Root.TFrame'); head.pack(fill='x')
        title_row=ttk.Frame(head,style='Root.TFrame'); title_row.pack(fill='x')
        ttk.Label(title_row,text=APP_TITLE,style='Title.TLabel').pack(side='left',anchor='w')
        self.busy=ttk.Progressbar(title_row,mode='indeterminate',length=100); self.busy.pack(side='right',padx=(8,0))
        ttk.Label(title_row,textvariable=self.status_var,style='Muted.TLabel').pack(side='right')
        toolbar=ttk.Frame(head,style='Root.TFrame'); toolbar.pack(fill='x',pady=(6,0))
        ttk.Button(toolbar,text='设置',command=self.open_settings).pack(side='left',padx=(0,6))
        ttk.Button(toolbar,text='打开提取目录',command=self.open_asset_library).pack(side='left',padx=(0,6))
        ttk.Button(toolbar,text='打开资源表目录',command=self.open_resource_tables).pack(side='left')
        ttk.Label(outer,text='播放器维护与独立人物资源提取分区运行；Catalog、路径、下载并发和提取策略统一在“设置”中调整。',style='Muted.TLabel').pack(anchor='w',pady=(3,8))
        tk.Frame(outer, height=2, bg='#0e7490', bd=0, highlightthickness=0).pack(fill='x', pady=(0, 12))

        progress=ttk.Frame(outer,style='Card.TFrame',padding=(12,9)); progress.pack(fill='x',pady=(0,10))
        prow=ttk.Frame(progress,style='Card.TFrame'); prow.pack(fill='x')
        ttk.Label(prow,text='当前任务进度',style='Section.TLabel').pack(side='left')
        ttk.Label(prow,textvariable=self.progress_stage_var,style='Card.TLabel').pack(side='left',padx=(12,0))
        ttk.Label(prow,textvariable=self.progress_percent_var,style='Card.TLabel').pack(side='right')
        self.task_progress=ttk.Progressbar(progress,mode='determinate',maximum=100,variable=self.progress_value)
        self.task_progress.pack(fill='x',pady=(7,4))
        ttk.Label(progress,textvariable=self.progress_detail_var,style='CardMuted.TLabel',justify='left',wraplength=1050).pack(anchor='w')

        self.workspace_tabs=ttk.Notebook(outer); self.workspace_tabs.pack(fill='both',expand=True)
        self.player_workspace=ttk.Frame(self.workspace_tabs,style='Root.TFrame')
        self.extract_workspace=ttk.Frame(self.workspace_tabs,style='Root.TFrame')
        self.workspace_tabs.add(self.player_workspace,text='播放器维护')
        self.workspace_tabs.add(self.extract_workspace,text='独立人物资源提取')

        # Workspace 1: retain all legacy player-specific workflows together.
        player_wrap=ttk.Frame(self.player_workspace,style='Root.TFrame',padding=(6,8,6,6)); player_wrap.pack(fill='both',expand=True)
        self.player_tabs=ttk.Notebook(player_wrap); self.player_tabs.pack(fill='both',expand=True)
        self.download_page=ttk.Frame(self.player_tabs,style='Root.TFrame')
        self.audit_page=ttk.Frame(self.player_tabs,style='Root.TFrame')
        self.maint_page=ttk.Frame(self.player_tabs,style='Root.TFrame')
        self.log_tab=ttk.Frame(self.player_tabs,style='Root.TFrame',padding=10)
        self.player_tabs.add(self.download_page,text='下载与处理')
        self.player_tabs.add(self.audit_page,text='资源检查 / 自动修复')
        self.player_tabs.add(self.maint_page,text='索引 / 公共资源整理')
        self.player_tabs.add(self.log_tab,text='运行日志')
        self.download_tab=self._scrollable_page(self.download_page)
        self.audit_tab=self._scrollable_page(self.audit_page)
        self.maint_tab=self._scrollable_page(self.maint_page)
        self._download_ui(); self._audit_ui(); self._maint_ui(); self._log_ui(self.log_tab, asset=False)
        for page in (self.download_tab,self.audit_tab,self.maint_tab):
            self._bind_page_wheel(page)

        # Workspace 2: resource catalog and extraction jobs are isolated from player maintenance.
        asset_wrap=ttk.Frame(self.extract_workspace,style='Root.TFrame',padding=(6,8,6,6)); asset_wrap.pack(fill='both',expand=True)
        self.asset_tabs=ttk.Notebook(asset_wrap); self.asset_tabs.pack(fill='both',expand=True)
        self.resource_page=ttk.Frame(self.asset_tabs,style='Root.TFrame')
        self.asset_log_tab=ttk.Frame(self.asset_tabs,style='Root.TFrame',padding=10)
        self.asset_tabs.add(self.resource_page,text='资源表与指定下载')
        self.asset_tabs.add(self.asset_log_tab,text='提取任务日志')
        self.resource_page_content=self._scrollable_page(self.resource_page,fill_height=True)
        self._resource_browser_ui(self.resource_page_content)
        self._bind_page_wheel(self.resource_page_content)
        self._log_ui(self.asset_log_tab, asset=True)

    # Widget classes that already scroll themselves; the page canvas must not steal their wheel.
    _SELF_SCROLLING=('Treeview','Text','Listbox')

    def _scrollable_page(self,parent,fill_height=False):
        """Wrap a page body in a vertically scrollable canvas.

        Tk clips anything taller than the window instead of scrolling, so every
        page whose content can grow (settings forms, filter cards, long help
        text) needs a canvas carrier. The returned frame is the real page body:
        build into it, then call ``_bind_page_wheel`` once the widgets exist.
        """
        holder=ttk.Frame(parent,style='Root.TFrame')
        holder.pack(fill='both',expand=True)
        holder.rowconfigure(0,weight=1); holder.columnconfigure(0,weight=1)
        canvas=tk.Canvas(holder,bg='#0b1020',highlightthickness=0,borderwidth=0)
        scroll=ttk.Scrollbar(holder,orient='vertical',command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.grid(row=0,column=0,sticky='nsew'); scroll.grid(row=0,column=1,sticky='ns')
        inner=ttk.Frame(canvas,style='Root.TFrame',padding=(10,10,10,18))
        window=canvas.create_window((0,0),window=inner,anchor='nw')

        def resize(_event=None):
            canvas.configure(scrollregion=canvas.bbox('all'))
            width=canvas.winfo_width()
            if width>1: canvas.itemconfigure(window,width=width)
            if fill_height:
                # Pages owning an expanding widget (the resource table) need the
                # body to fill the viewport, otherwise the widget collapses to
                # its requested height.
                height=canvas.winfo_height()
                if height>1: canvas.itemconfigure(window,height=max(height,inner.winfo_reqheight()))
                canvas.configure(scrollregion=canvas.bbox('all'))

        inner.bind('<Configure>',resize)
        canvas.bind('<Configure>',resize)
        inner.scroll_canvas=canvas
        inner.scroll_bar=scroll
        return inner

    def _descendants(self,widget):
        for child in widget.winfo_children():
            yield child
            yield from self._descendants(child)

    def _bind_page_wheel(self,widget,canvas=None):
        """Route the wheel of every child to the page canvas.

        Binding per widget (not ``bind_all``) keeps the wheel from being hijacked
        globally: entering one page used to rebind the whole application, so the
        table and log text boxes stopped scrolling themselves. Self-scrolling
        widgets are skipped outright, and a page that already fits returns None
        so the widget's own binding still runs.
        """
        if canvas is None:
            canvas=getattr(widget,'scroll_canvas',None)
        if canvas is None: return

        def on_wheel(event):
            first,last=canvas.yview()
            if first<=0.0 and last>=1.0: return None
            num=getattr(event,'num',None)
            if num==4: step=-1
            elif num==5: step=1
            else: step=-1 if getattr(event,'delta',0)>0 else 1
            canvas.yview_scroll(step,'units')
            return 'break'

        for w in [widget,*self._descendants(widget)]:
            if w.winfo_class() in self._SELF_SCROLLING: continue
            w.bind('<MouseWheel>',on_wheel)
            w.bind('<Button-4>',on_wheel)
            w.bind('<Button-5>',on_wheel)

        def on_canvas_wheel(event):
            # The empty margin beside the form must scroll too.
            first,last=canvas.yview()
            if first<=0.0 and last>=1.0: return None
            canvas.yview_scroll(-1 if getattr(event,'delta',0)>0 else 1,'units')
            return 'break'
        canvas.bind('<MouseWheel>',on_canvas_wheel)

    def _card(self,parent,title,desc=None):
        f=ttk.Frame(parent,style='Card.TFrame',padding=14); f.pack(fill='x',pady=(0,10))
        ttk.Label(f,text=title,style='Section.TLabel').pack(anchor='w')
        if desc: ttk.Label(f,text=desc,style='CardMuted.TLabel',justify='left',wraplength=780).pack(anchor='w',pady=(3,10))
        return f

    def _download_ui(self):
        card=self._card(self.download_tab,'按 ID 下载 / 一键下载并处理','保留原下载器功能。所有原始 Bundle 统一缓存在维护器目录 raw_bundles 中，不再按任务分文件夹；同名 Bundle 已存在时直接复用。下载并处理只处理本次清单，不扫描历史缓存。支持角色 ID、11 位剧情 ID、BGM/SE/BG 等具体资源 ID。')
        self.ids_text=tk.Text(card,height=5,bg='#0a1425',fg='#e8eef8',insertbackground='#fff',relief='flat',font=('Consolas',10))
        self.ids_text.pack(fill='x')
        opts=ttk.Frame(card,style='Card.TFrame'); opts.pack(fill='x',pady=(10,0))
        ttk.Checkbutton(opts,text='下载并处理后自动更新索引',variable=self.auto_index_var).pack(side='left')
        row=ttk.Frame(card,style='Card.TFrame'); row.pack(fill='x',pady=(10,0))
        ttk.Button(row,text='仅下载',command=lambda:self.download_ids(False)).pack(side='left')
        ttk.Button(row,text='下载并处理',style='Accent.TButton',command=lambda:self.download_ids(True)).pack(side='left',padx=8)
        ttk.Button(row,text='查看 Catalog 匹配（不下载）',command=self.list_matches).pack(side='left')
        ttk.Button(row,text='打开 Bundle 缓存',command=lambda:self.open_path(self._resolve_configured_path(self.raw_bundle_root_var.get(), TOOL_DIR/'raw_bundles'))).pack(side='left',padx=8)

        local=self._card(self.download_tab,'处理本地 Bundle','选择的 .bundle 会复制到维护器自己的统一 raw_bundles 缓存，并且只处理本次所选文件；不会扫描或转换缓存中的历史 Bundle。')
        ttk.Button(local,text='选择并处理本地 Bundle',style='Accent.TButton',command=self.process_local).pack(anchor='w')

    def _audit_ui(self):
        card=self._card(self.audit_tab,'全剧情资源体检（30 线程）','读取 data_r18_all/stories 下所有 story.json，按剧情实际引用检查公共背景、BGM、SE、Voice/BGV、剧本文本以及 Live2D moc/model3/texture/motion。只检查不会修改文件。')
        ttk.Label(card,textvariable=self.audit_summary_var,style='Card.TLabel').pack(anchor='w',pady=(0,10))
        row=ttk.Frame(card,style='Card.TFrame'); row.pack(fill='x')
        ttk.Button(row,text='检查全部剧情',style='Accent.TButton',command=self.audit_only).pack(side='left')
        ttk.Button(row,text='检查并自动补全缺失资源',command=self.audit_and_repair).pack(side='left',padx=8)
        ttk.Button(row,text='打开检查报告目录',command=lambda:self.open_path(REPORT_DIR)).pack(side='left')
        helpc=self._card(self.audit_tab,'自动补全策略','如果刚执行过“检查全部剧情”，随后点击“检查并自动补全”会直接复用上次报告，不再重新扫描全部 story.json；只定向复核报告中有问题的剧情。\n公共 BG/BGM/SE：先检查现有多路径/公共池，确实缺失才精确下载。剧情私有 Voice/BGV、Live2D/剧本文本：只选择与缺失类型对应的 Bundle，不再把整套剧情资源全部重新下载/转换。\n所有 Bundle 共用维护器目录 raw_bundles 扁平缓存，修复后只复检受影响剧情并合并回完整报告。')

        full=self._card(
            self.audit_tab,
            'Catalog 全量补充剧情包',
            '先从 Catalog 的人物立绘（charastand）确认 9 位角色 ID，再检索该角色对应的 11 位剧情 ID，建立“角色 → 剧情”映射并与本地 story.json 对比。\n'
            '“扫描映射”只生成缺口报告；“全量补充”会以人物立绘确认的 9 位角色 ID 为起点，对应检索 11 位剧情 ID，只下载缺失剧情的剧本、Voice/BGV、Live2D、缩略图，并补齐缺失人物立绘；随后调用现有流水线提取 story 实际引用的 BG/BGM/SE 并更新索引。已有完整剧情不会重复下载。下载使用最多 30 线程，顶部会实时显示当前阶段、数量和百分比。'
        )
        ttk.Label(full,textvariable=self.full_story_summary_var,style='Card.TLabel').pack(anchor='w',pady=(0,10))
        frow=ttk.Frame(full,style='Card.TFrame'); frow.pack(fill='x')
        ttk.Button(frow,text='扫描 Catalog 剧情映射',command=self.full_story_scan).pack(side='left')
        ttk.Button(frow,text='全量补充缺失剧情',style='Accent.TButton',command=self.full_story_repair).pack(side='left',padx=8)
        ttk.Button(frow,text='打开报告目录',command=lambda:self.open_path(REPORT_DIR)).pack(side='left')

    def _maint_ui(self):
        card=self._card(self.maint_tab,'索引更新','根据每个 story.json 实际引用重建 BGM/SE 公共索引、剧情索引和缩略图索引，同时修复缺失 cue.paths。')
        ttk.Button(card,text='更新 / 修复全部索引',style='Accent.TButton',command=lambda:self.maintenance('index')).pack(anchor='w')

        org=self._card(self.maint_tab,'公共资源整理','公共池位置：data/audio/bgm/decoded 与 data/audio/se/decoded/misc。任何删除操作只处理 SHA-256 完全相同的副本。')
        grid=ttk.Frame(org,style='Card.TFrame'); grid.pack(fill='x')
        actions=[
            ('只扫描重复资源','report','只统计，不改文件。建议首次先运行。'),
            ('建立公共池','pool','复制到公共池，保留旧副本，兼容性最高。'),
            ('硬链接去重（推荐）','link','旧路径继续存在，但相同内容只占一份磁盘空间。'),
            ('仅保留公共池','pool_only','迁入公共池后删除完全相同旧副本、清空无用空目录，并强制同步索引。'),
        ]
        for i,(label,key,desc) in enumerate(actions):
            box=ttk.Frame(grid,style='Card.TFrame',padding=(0,7)); box.grid(row=i,column=0,sticky='ew')
            ttk.Button(box,text=label,command=lambda k=key:self.maintenance(k)).pack(side='left')
            ttk.Label(box,text=desc,style='CardMuted.TLabel',wraplength=720).pack(side='left',padx=(12,0))
        grid.columnconfigure(0,weight=1)

    def _log_ui(self, parent, asset=False):
        top=ttk.Frame(parent,style='Root.TFrame'); top.pack(fill='x')
        if asset:
            ttk.Button(top,text='打开提取目录',command=self.open_asset_library).pack(side='left',padx=8)
            target='asset_log'
        else:
            ttk.Button(top,text='打开项目目录',command=lambda:self.open_path(Path(self.project_var.get()))).pack(side='left',padx=8)
            target='log'
        ttk.Button(top,text='清空日志',command=lambda t=target:self._clear_log(t)).pack(side='left')
        ttk.Button(top,text='停止当前任务',command=self.stop_task).pack(side='right')
        widget=tk.Text(parent,bg='#08101d',fg='#dce8f8',insertbackground='#fff',relief='flat',font=('Consolas',9),wrap='word')
        widget.pack(fill='both',expand=True,pady=(8,0))
        widget.tag_configure('error',foreground='#ff9b9b'); widget.tag_configure('ok',foreground='#8fe3a2'); widget.tag_configure('info',foreground='#8fc8ff')
        setattr(self, target, widget)

    def _catalog_url_changed(self, *_args):
        # Auto-recognize a full URL while the user edits/pastes it; incomplete
        # intermediate text is harmless and will not trigger a network request.
        try:
            parsed=parse_catalog_url(self.catalog_url_var.get())
            self.catalog_base_url=parsed['base_url']
            version=parsed.get('version','')
            if version.isdigit(): self.version_var.set(version)
            self.catalog_url_status_var.set(f"已识别 | 版本：{version or '未识别'} | Bundle 基础地址：{parsed['base_url']}")
            self._save_config()
        except Exception:
            self.catalog_base_url=''
            if hasattr(self,'catalog_url_status_var'):
                self.catalog_url_status_var.set('地址尚未完整识别；请检查是否以 catalog_1.bin 结尾。')

    def _parse_catalog_url(self, show_error=False):
        try:
            parsed=parse_catalog_url(self.catalog_url_var.get())
            self.catalog_base_url=parsed['base_url']
            version=parsed.get('version','')
            if version.isdigit(): self.version_var.set(version)
            self.catalog_url_status_var.set(f"已识别 | 版本：{version or '未识别'} | Bundle 基础地址：{parsed['base_url']}")
            self._save_config()
            return parsed
        except Exception as exc:
            self.catalog_base_url=''
            self.catalog_url_status_var.set(f'地址无效：{exc}')
            if show_error: messagebox.showwarning('Catalog 地址无效',str(exc))
            return None

    def download_catalog_from_url(self):
        parsed=self._parse_catalog_url(show_error=True)
        if not parsed: return
        raw_destination=self.catalog_var.get().strip()
        destination=Path(raw_destination).expanduser() if raw_destination else TOOL_DIR/'catalog_1.bin'
        if not destination.is_absolute(): destination=TOOL_DIR/destination
        cmd=self._py('catalog_asset_tool.py','--fetch-catalog','--url',self.catalog_url_var.get().strip(),'--destination',destination)
        self.run_commands([(cmd,{0})],'下载并验证 Catalog',callback=self._after_catalog_download)

    def _after_catalog_download(self):
        self.catalog_url_status_var.set(f'Catalog 已下载并通过 Bundle 名称校验：{self.catalog_var.get()}')
        self.load_resource_table()

    def probe_catalog_version(self):
        """按给定范围探测 Catalog 地址，取范围内最新的可用版本。

        版本号是稀疏的（14774 / 14794 / 14834 存在，14790 / 14793 / 14800 不存在），
        所以只探「第一个命中就停」是不够的——默认从当前版本往后探一段，
        范围内每一个版本号都会被请求到，最后取命中里最大的那个。
        范围可以手动改，默认起点＝当前地址里的版本号。
        """
        if getattr(self, '_probe_running', False):
            self._probe_cancel = True
            self.probe_status_var.set('正在停止探测…')
            return

        # 起点：优先用输入框里填的；留空则取当前 Catalog 地址里的版本号
        start_text = str(self.probe_start_var.get()).strip()
        if not start_text:
            try:
                parsed = parse_catalog_url(self.catalog_url_var.get().strip())
                start_text = str(parsed.get('version') or '').strip()
            except Exception:
                start_text = ''
            if start_text:
                self.probe_start_var.set(start_text)
        if not start_text.isdigit():
            self.probe_status_var.set('起始版本号需要是数字：填当前用的版本即可（例如 14794）。')
            return

        end_text = str(self.probe_end_var.get()).strip()
        if end_text and not end_text.isdigit():
            self.probe_status_var.set('结束版本号需要是数字，或留空自动取起始 + 跨度。')
            return
        try:
            span = int(str(self.probe_span_var.get()).strip() or 0)
        except Exception:
            span = 0
        if span <= 0:
            span = catalog_probe.DEFAULT_SPAN
        start_v = int(start_text)
        end_v = int(end_text) if end_text else start_v + span
        if end_v < start_v:
            start_v, end_v = end_v, start_v

        try:
            segments = int(str(self.probe_segments_var.get()).strip() or 0)
        except Exception:
            segments = 0
        segments = max(1, min(catalog_probe.MAX_SEGMENTS, segments or catalog_probe.DEFAULT_SEGMENTS))

        self.proxy_var.set(self.proxy_var.get().strip())
        net_fetch.set_proxy(self.proxy_var.get().strip() or None)

        self._probe_running = True
        self._probe_cancel = False
        try:
            self.probe_button.configure(text='取消探测')
        except Exception:
            pass
        total = end_v - start_v + 1
        self.probe_status_var.set(f'探测 {start_v}–{end_v}（{total} 个版本号，{segments} 段并发）…')

        def on_step(version, kind, done, total_):
            self.log_queue.put(('__probe_step__', version, kind, done, total_))

        def work():
            try:
                result = catalog_probe.scan_range(
                    start_v, end_v,
                    segments=segments,
                    on_step=on_step,
                    should_stop=lambda: self._probe_cancel,
                )
            except Exception as exc:
                self.log_queue.put(('__probe_done__', None, f'探测中断：{exc}'))
                return
            self.log_queue.put(('__probe_done__', result, ''))

        threading.Thread(target=work, daemon=True).start()

    def _finish_probe(self, result, error):
        """探测定案（主线程）。命中则写回地址并询问是否立刻下载。"""
        self._probe_running = False
        self._probe_cancel = False
        try:
            self.probe_button.configure(text='自动探测新版本')
        except Exception:
            pass
        if error or result is None:
            self.probe_status_var.set(error or '探测未完成。')
            self._append(f'[探测] {error or "探测未完成"}\n', 'error')
            return
        if getattr(result, 'cancelled', False):
            # 用户中途点了取消：只报已经看到什么，不动地址
            cancelled_note = f'已探测 {result.probed}/{result.total} 个版本号'
            if result.hits:
                cancelled_note += f'，已命中 {result.version}'
            self.probe_status_var.set('已取消（' + cancelled_note + '）。地址未改动。')
            self._append(f'[探测] 已取消，{cancelled_note}\n', 'error')
            return

        if not result.found:
            self.probe_status_var.set(result.reason + '。可以改大结束版本号后再试。')
            self._append(f'[探测] {result.reason}\n', 'error')
            return

        old_version = ''
        try:
            old_version = str(parse_catalog_url(self.catalog_url_var.get()).get('version') or '')
        except Exception:
            pass
        hits = getattr(result, 'hits', []) or []
        hit_note = f'，范围内命中 {len(hits)} 个版本（{", ".join(v for v, _s in hits[:6])}）' if len(hits) > 1 else ''

        if old_version == result.version:
            # 起点就是最新版本：不要覆盖地址，也不要反复弹下载
            summary = (f'当前已是最新版本 {result.version}'
                       f'（已探测 {result.probed}/{result.total} 个版本号{hit_note}）')
            self.probe_status_var.set(summary + '。')
            self._append(f'[探测] {summary}\n', 'ok')
            return

        if old_version and old_version.isdigit() and int(result.version) < int(old_version):
            # 用户给的区间比当前版本还旧：只报告，不改地址，免得误降级
            summary = (f'范围内最新是 {result.version}，比当前使用的 {old_version} 更旧'
                       f'（已探测 {result.probed}/{result.total} 个版本号{hit_note}）')
            self.probe_status_var.set(summary + '。地址未改动。')
            self._append(f'[探测] {summary}\n', 'error')
            return

        self.catalog_url_var.set(result.url)  # trace 会同步版本号与基础地址并落盘
        self.probe_end_var.set(result.version)
        size_mb = result.size / (1024 * 1024)
        summary = (f'找到新版本 {result.version}（{size_mb:.1f} MB，'
                   f'已探测 {result.probed}/{result.total} 个版本号{hit_note}）')
        if old_version:
            summary += f'，当前 {old_version}'
        self.probe_status_var.set(summary + '。地址已填好，可以直接下载。')
        self._append(f'[探测] {summary}\n[探测] {result.url}\n', 'ok')
        if messagebox.askyesno('发现新版本',
                               f'{summary}\n\n地址已自动填入。现在下载并更新 Catalog 吗？',
                               parent=getattr(self, 'settings_window', None) or self):
            self.download_catalog_from_url()

    def _resource_browser_ui(self,parent):
        outer=ttk.Frame(parent,style='Root.TFrame',padding=10); outer.pack(fill='both',expand=True)
        head=ttk.Frame(outer,style='Root.TFrame'); head.pack(fill='x')
        ttk.Label(head,text='完整 Catalog 资源表',style='Title.TLabel').pack(side='left')
        ttk.Label(head,text='先锁定人物，再一次性下载并提取。产物落 <资源库>/<人物ID>/，只含合成立绘与剧情 L2D。',style='Muted.TLabel').pack(side='left',padx=(14,0))

        # Filter card: keyword / character / kind / scope / extract state.
        filters=ttk.Frame(outer,style='Card.TFrame',padding=10); filters.pack(fill='x',pady=(10,8))
        ttk.Label(filters,text='关键字（名称 / 剧情ID / 路径）',style='Card.TLabel').grid(row=0,column=0,sticky='w')
        ttk.Entry(filters,textvariable=self.resource_query_var,width=34).grid(row=1,column=0,sticky='ew',pady=(3,0))
        ttk.Label(filters,text='人物ID',style='Card.TLabel').grid(row=0,column=1,sticky='w',padx=(10,0))
        self.resource_character_filter_combo=ttk.Combobox(filters,textvariable=self.resource_character_filter_var,state='readonly',width=13,values=['全部人物']); self.resource_character_filter_combo.grid(row=1,column=1,padx=(10,0),pady=(3,0))
        ttk.Label(filters,text='资源类别',style='Card.TLabel').grid(row=0,column=2,sticky='w',padx=(10,0))
        self.resource_kind_combo=ttk.Combobox(filters,textvariable=self.resource_kind_var,state='readonly',width=16,values=['全部类型']); self.resource_kind_combo.grid(row=1,column=2,padx=(10,0),pady=(3,0))
        ttk.Label(filters,text='范围',style='Card.TLabel').grid(row=0,column=3,sticky='w',padx=(10,0))
        self.resource_scope_combo=ttk.Combobox(filters,textvariable=self.resource_scope_var,state='readonly',width=9,values=['全部范围','公共','R18','未判定']); self.resource_scope_combo.grid(row=1,column=3,padx=(10,0),pady=(3,0))
        ttk.Label(filters,text='提取状态',style='Card.TLabel').grid(row=0,column=4,sticky='w',padx=(10,0))
        self.resource_extract_combo=ttk.Combobox(filters,textvariable=self.resource_extract_var,state='readonly',width=9,values=['全部','未提取','已提取']); self.resource_extract_combo.grid(row=1,column=4,padx=(10,0),pady=(3,0))
        btns=ttk.Frame(filters,style='Card.TFrame'); btns.grid(row=2,column=0,columnspan=5,sticky='w',pady=(8,0))
        ttk.Button(btns,text='应用筛选',command=self._apply_resource_filter).pack(side='left')
        ttk.Button(btns,text='重置筛选',command=self._reset_resource_filter).pack(side='left',padx=(6,0))
        self.resource_load_button=ttk.Button(btns,text='重新载入本地 Catalog',command=lambda:self.load_resource_table(save_delta=False)); self.resource_load_button.pack(side='left',padx=(6,0))
        self.added_view_button=ttk.Button(btns,text='查看本次新增',command=self.toggle_added_view,state='disabled'); self.added_view_button.pack(side='left',padx=(6,0))
        filters.columnconfigure(0,weight=1)

        # Character-first action card: the primary workflow is one character at a time.
        charcard=ttk.Frame(outer,style='Card.TFrame',padding=10); charcard.pack(fill='x',pady=(8,0))
        ttk.Label(charcard,text='人物提取',style='Section.TLabel').grid(row=0,column=0,sticky='w')
        ttk.Label(charcard,text='人物特征 ID（9 位）',style='Card.TLabel').grid(row=1,column=0,sticky='w',pady=(7,0))
        ttk.Entry(charcard,textvariable=self.resource_character_var,width=14).grid(row=1,column=1,sticky='w',padx=(8,0),pady=(7,0))
        ttk.Button(charcard,text='获取该人物全部并提取',style='Accent.TButton',command=self.download_character_resources).grid(row=1,column=2,sticky='w',padx=(8,0),pady=(7,0))
        ttk.Button(charcard,text='仅筛选到该人物',command=self.filter_to_character).grid(row=1,column=3,sticky='w',padx=(6,0),pady=(7,0))
        ttk.Button(charcard,text='选中该人物资源',command=self.select_character_resources).grid(row=1,column=4,sticky='w',padx=(6,0),pady=(7,0))
        ttk.Label(charcard,textvariable=self.character_extract_var,style='CardMuted.TLabel',wraplength=980).grid(row=2,column=0,columnspan=5,sticky='w',pady=(8,0))
        charcard.columnconfigure(5,weight=1)

        pagebar=ttk.Frame(outer,style='Root.TFrame'); pagebar.pack(fill='x',pady=(0,5))
        ttk.Label(pagebar,textvariable=self.resource_status_var,style='Muted.TLabel').pack(side='left',fill='x',expand=True)
        ttk.Button(pagebar,text='上一页',command=lambda:self._change_resource_page(-1)).pack(side='left',padx=(6,0))
        ttk.Label(pagebar,textvariable=self.resource_page_var,style='Muted.TLabel').pack(side='left',padx=8)
        ttk.Button(pagebar,text='下一页',command=lambda:self._change_resource_page(1)).pack(side='left')

        table_frame=ttk.Frame(outer,style='Root.TFrame'); table_frame.pack(fill='both',expand=True)
        columns=('name','kind','character_ids','story_ids','downloaded','extracted')
        self.resource_tree=ttk.Treeview(table_frame,columns=columns,show='headings',selectmode='extended',height=13)
        headings={'name':'资源名称 / Bundle','kind':'资源类型','character_ids':'人物ID','story_ids':'剧情ID','downloaded':'已下载','extracted':'已提取'}
        widths={'name':680,'kind':190,'character_ids':100,'story_ids':115,'downloaded':72,'extracted':72}
        for col in columns:
            self.resource_tree.heading(col,text=headings[col])
            self.resource_tree.column(col,width=widths[col],minwidth=60,stretch=(col=='name'))
        vs=ttk.Scrollbar(table_frame,orient='vertical',command=self.resource_tree.yview)
        hs=ttk.Scrollbar(table_frame,orient='horizontal',command=self.resource_tree.xview)
        self.resource_tree.configure(yscrollcommand=vs.set,xscrollcommand=hs.set)
        self.resource_tree.grid(row=0,column=0,sticky='nsew'); vs.grid(row=0,column=1,sticky='ns'); hs.grid(row=1,column=0,sticky='ew')
        table_frame.rowconfigure(0,weight=1); table_frame.columnconfigure(0,weight=1)
        self.resource_tree.bind('<Double-1>',self._resource_row_double_click)
        self.resource_tree.bind('<<TreeviewSelect>>',self._resource_selection_changed)
        self.resource_tree.bind('<MouseWheel>',lambda e:(self.resource_tree.yview_scroll(-1 if e.delta>0 else 1,'units'),'break')[1])
        self.resource_tree.bind('<Button-4>',lambda e:(self.resource_tree.yview_scroll(-1,'units'),'break')[1])
        self.resource_tree.bind('<Button-5>',lambda e:(self.resource_tree.yview_scroll(1,'units'),'break')[1])

        detail=ttk.Frame(outer,style='Card.TFrame',padding=(10,6)); detail.pack(fill='x',pady=(4,0))
        self.resource_detail_var=tk.StringVar(value='选择资源行后显示完整 Bundle 名称、推断路径与关联信息。')
        ttk.Label(detail,textvariable=self.resource_detail_var,style='CardMuted.TLabel',wraplength=1200,justify='left').pack(fill='x')

        actions=ttk.Frame(outer,style='Card.TFrame',padding=10); actions.pack(fill='x',pady=(8,0))
        ttk.Label(actions,text='批量操作',style='Section.TLabel').grid(row=0,column=0,sticky='w')
        ttk.Button(actions,text='下载选中项',command=self.download_selected_resources).grid(row=0,column=1,padx=(10,0),sticky='w')
        ttk.Button(actions,text='下载当前筛选全部',command=self.download_filtered_resources).grid(row=0,column=2,padx=(6,0),sticky='w')
        selbar=ttk.Frame(actions,style='Card.TFrame'); selbar.grid(row=1,column=0,columnspan=5,sticky='w',pady=(8,0))
        ttk.Button(selbar,text='全选本页',command=self.select_current_resource_page).pack(side='left')
        ttk.Button(selbar,text='全选筛选结果',command=self.select_all_filtered_resources).pack(side='left',padx=(6,0))
        ttk.Button(selbar,text='反选筛选结果',command=self.invert_filtered_resources).pack(side='left',padx=(6,0))
        ttk.Button(selbar,text='清空选择',command=self.clear_resource_selection).pack(side='left',padx=(6,0))
        ttk.Label(actions,text='下载与提取策略在“设置 → 下载与提取”统一控制；人物模式不会在库里写 Unity 原始目录。',style='CardMuted.TLabel',wraplength=980).grid(row=2,column=0,columnspan=5,sticky='w',pady=(8,0))
        ttk.Label(actions,textvariable=self.resource_table_summary_var,style='CardMuted.TLabel').grid(row=3,column=0,columnspan=5,sticky='w',pady=(7,0))

        filebar=ttk.Frame(outer,style='Root.TFrame'); filebar.pack(fill='x',pady=(7,0))
        ttk.Button(filebar,text='打开提取目录',command=self.open_asset_library).pack(side='left')
        ttk.Button(filebar,text='打开资源表目录',command=self.open_resource_tables).pack(side='left',padx=(6,0))
        ttk.Button(filebar,text='打开新增资源表',command=self.open_added_resource_table).pack(side='left',padx=(6,0))
        ttk.Button(filebar,text='清理历史原始目录镜像',command=self.cleanup_legacy_mirrors).pack(side='left',padx=(6,0))
        self.selected_resource_count_var=tk.StringVar(value='已选 0 项（可跨页累积）')
        ttk.Label(filebar,textvariable=self.selected_resource_count_var,style='Muted.TLabel').pack(side='right')
        self.resource_query_var.trace_add('write',self._resource_filter_changed)
        for combo in (self.resource_kind_combo,self.resource_scope_combo,self.resource_extract_combo,self.resource_character_filter_combo):
            combo.bind('<<ComboboxSelected>>',lambda _e:self._apply_resource_filter())

    def cleanup_legacy_mirrors(self):
        """Remove legacy <id>/Assets/... dumps and loose .bin objects."""
        # Converted packs keep their portraits and story data; only the old raw
        # Unity path mirror and exported .bin blobs are removed here.
        root=Path(self.asset_library_var.get().strip() or (TOOL_DIR/'catalog_asset_library')).expanduser()
        if not root.is_absolute(): root=TOOL_DIR/root
        if not root.is_dir():
            return messagebox.showinfo('没有可清理目录','提取目录不存在：\n'+str(root))
        targets=[]
        for d in root.iterdir():
            if not d.is_dir(): continue
            paths=[]
            if (d/'Assets').is_dir(): paths.append(d/'Assets')
            paths.extend(q for q in d.glob('*.bin') if q.is_file())
            if paths: targets.append((d,paths))
        if not targets:
            return messagebox.showinfo('无需清理','没有发现历史遗留的原始目录镜像或裸 .bin 对象。')
        files=0
        for _d,ps in targets:
            for q in ps:
                files += 1 if q.is_file() else sum(1 for _ in q.rglob('*') if _.is_file())
        preview='\n'.join(d.name for d,_p in targets[:8])
        if len(targets)>8: preview+='\n… 共 %d 个目录' % len(targets)
        if not messagebox.askyesno('清理历史原始目录镜像',
                                   '发现 %d 个目录仍含原始 Unity 路径镜像或裸 .bin：\n%s\n\n将删除约 %s 个文件；已转换的立绘与剧情数据不受影响。\n\n继续吗？' % (len(targets),preview,format(files,','))):
            return
        removed=0; failed=0
        for d,ps in targets:
            for q in ps:
                try:
                    if q.is_dir():
                        removed+=sum(1 for _ in q.rglob('*') if _.is_file())
                        shutil.rmtree(q)
                    elif q.exists():
                        q.unlink(); removed+=1
                except Exception as exc:
                    failed+=1; self._append('[WARN] 清理失败 %s: %s\n' % (q,exc),'error')
            try:
                if d.is_dir() and not any(d.iterdir()): d.rmdir()
            except Exception: pass
        self._append('[CLEANUP] 已删除 %s 个文件，失败 %d 项。\n' % (format(removed,','),failed),'ok')
        self._apply_resource_filter()

    def _extracted_character_ids(self):
        """Character ids already converted in the library (no raw Unity mirror)."""
        try:
            root=Path(self.asset_library_var.get().strip() or (TOOL_DIR/'catalog_asset_library')).expanduser()
            if not root.is_absolute(): root=TOOL_DIR/root
            if not root.is_dir(): return set()
            ids=set()
            for p in root.iterdir():
                if not (p.is_dir() and p.name.isdigit() and len(p.name)==9): continue
                # A directory holding an Assets/ subtree is a legacy raw dump, not a
                # converted character pack; treat it as not extracted.
                if (p/'Assets').is_dir(): continue
                # A real pack carries composited portraits and/or per-story payload.
                portraits=[q for q in p.glob('*.png') if not q.name.startswith('thumb')]
                # Flat packages carry <story_id>/ folders (11 digits) and no story/ wrapper.
                stories=[q for q in p.iterdir() if q.is_dir() and re.fullmatch(r'\d{11}',q.name)]
                if portraits or stories or (p/'story').is_dir():
                    ids.add(p.name)
            return ids
        except Exception:
            return set()

    def filter_to_character(self):
        cid=self.resource_character_var.get().strip()
        if not re.fullmatch(r'\d{9}',cid):
            return messagebox.showwarning('人物 ID','请输入 9 位人物特征 ID，例如 102401001。')
        values=list(self.resource_character_filter_combo['values'])
        if cid not in values: values.append(cid)
        self.resource_character_filter_combo['values']=values
        self.resource_character_filter_var.set(cid)
        self._apply_resource_filter()

    def select_character_resources(self):
        cid=self.resource_character_var.get().strip()
        if not re.fullmatch(r'\d{9}',cid):
            return messagebox.showwarning('人物 ID','请输入 9 位人物特征 ID，例如 102401001。')
        self._capture_visible_resource_selection()
        wanted=[r.get('name','') for r in self.resource_filtered_records
                if cid in str(r.get('character_ids','')) or any(s.startswith(cid) for s in str(r.get('story_ids','')).split())]
        if not wanted:
            return messagebox.showinfo('没有匹配','当前筛选结果里没有该人物的资源，请先重置筛选。')
        self.resource_selected_names.update(x for x in wanted if x)
        self._render_keeping_selection()

    def _resolve_configured_path(self,value,fallback):
        raw=str(value or '').strip()
        path=Path(raw).expanduser() if raw else Path(fallback)
        if not path.is_absolute(): path=TOOL_DIR/path
        return path.resolve()

    def _io_workers(self):
        try: return max(1,min(64,int(self.download_workers_var.get())))
        except Exception: return IO_WORKERS

    def _choose_path_into(self,var,folder=False,title='选择目录',filetypes=None):
        current=self._resolve_configured_path(var.get(),TOOL_DIR)
        if folder:
            chosen=filedialog.askdirectory(title=title,initialdir=str(current))
        else:
            chosen=filedialog.askopenfilename(title=title,initialdir=str(current.parent),filetypes=filetypes or [('所有文件','*.*')])
        if chosen:
            var.set(chosen)
            self._save_config()

    def open_resource_tables(self):
        path=self._resolve_configured_path(self.resource_table_root_var.get(),TOOL_DIR/'resource_tables')
        path.mkdir(parents=True,exist_ok=True)
        self.open_path(path)

    def open_added_resource_table(self):
        path=self._resolve_configured_path(self.resource_table_root_var.get(),TOOL_DIR/'resource_tables')/'新增资源表.csv'
        if path.is_file():
            try: os.startfile(path)
            except Exception: self.open_path(path.parent)
        else:
            messagebox.showinfo('尚无新增资源表','请先加载或更新 Catalog，程序会自动生成新增资源清单。')

    def _added_table_path(self):
        return self._resolve_configured_path(self.resource_table_root_var.get(),TOOL_DIR/'resource_tables')/ADDED_TABLE_JSON

    def _load_added_table(self):
        """Refresh the delta list from the last Catalog-update report."""
        try:
            payload=load_table_payload(self._added_table_path())
        except Exception:
            payload={}
        rows=[row for row in (payload.get('records') or []) if isinstance(row,dict)]
        self.added_records=rows
        self.added_meta=payload
        if hasattr(self,'added_view_button'):
            try: self.added_view_button.configure(state='normal' if rows else 'disabled')
            except Exception: pass
        if not rows and self._viewing_added:
            self._viewing_added=False
            if hasattr(self,'added_view_button'):
                try: self.added_view_button.configure(text='查看本次新增')
                except Exception: pass
        return rows

    def toggle_added_view(self):
        if not self.added_records:
            messagebox.showinfo('尚无新增资源','上一次 Catalog 更新没有新增资源，或还没有生成新增资源表。请先更新 Catalog。')
            return
        self._viewing_added=not self._viewing_added
        try:
            self.added_view_button.configure(text='返回全部资源' if self._viewing_added else '查看本次新增')
        except Exception: pass
        self._refresh_resource_kind_values()
        self.resource_page_index=0
        self._apply_resource_filter()

    def _refresh_resource_kind_values(self):
        """Keep the kind dropdown in step with the view currently in the table."""
        if not hasattr(self,'resource_kind_combo'): return
        source=self._resource_source_records()
        kinds=sorted({r.get('kind','') for r in source if r.get('kind')})
        values=['全部类型']+kinds
        try: self.resource_kind_combo.configure(values=values)
        except Exception: return
        if self.resource_kind_var.get() not in values: self.resource_kind_var.set('全部类型')

    def _resource_source_records(self):
        return self.added_records if self._viewing_added else self.resource_records

    def _resource_scope_label(self):
        return '本次新增资源 ' if self._viewing_added else 'Catalog '

    def _render_keeping_selection(self):
        """Re-render without letting the capture pass overwrite programmatic picks.

        Bulk selectors add names to ``resource_selected_names`` directly, so the
        capture step at the top of a re-render would diff them away against the
        currently rendered rows. Skip that capture once.
        """
        self._rendering_resource_tree=True
        self._render_resource_page()
        self._update_selected_count()

    def select_all_filtered_resources(self):
        self.resource_selected_names.update(r.get('name','') for r in self.resource_filtered_records if r.get('name'))
        self._render_keeping_selection()

    def invert_filtered_resources(self):
        for row in self.resource_filtered_records:
            name=row.get('name','')
            if not name: continue
            if name in self.resource_selected_names: self.resource_selected_names.discard(name)
            else: self.resource_selected_names.add(name)
        self._render_keeping_selection()
        self._resource_selection_changed()

    def quick_select_resource_kinds(self, needles):
        lowered=tuple(str(x).lower() for x in needles)
        matched=[r for r in self.resource_filtered_records if any(n in str(r.get('kind','')).lower() or n in str(r.get('name','')).lower() for n in lowered)]
        if not matched:
            messagebox.showinfo('没有匹配资源','当前筛选结果中没有匹配的资源类型。请先清空或调整筛选条件。'); return
        self.resource_selected_names.update(r.get('name','') for r in matched if r.get('name'))
        self._render_keeping_selection()
        self.resource_status_var.set(f'快速选择完成：新增勾选 {len(matched):,} 条匹配资源（可跨页累积）。')

    def open_settings(self):
        if getattr(self,'settings_window',None) is not None and self.settings_window.winfo_exists():
            self.settings_window.deiconify(); self.settings_window.lift(); return
        win=tk.Toplevel(self); self.settings_window=win
        win.title('Dot 离线资源维护器 - 设置')
        win.configure(bg='#0b1020')
        sw=max(640,self.winfo_screenwidth()); sh=max(480,self.winfo_screenheight())
        win.geometry(f'{min(920,sw-30)}x{min(690,sh-60)}'); win.minsize(620,440)
        win.transient(self)
        outer=ttk.Frame(win,style='Root.TFrame',padding=14); outer.pack(fill='both',expand=True)
        ttk.Label(outer,text='设置',style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer,text='路径与 Catalog、下载并发、提取方式在此统一调整；保存后立即用于后续任务。',style='Muted.TLabel').pack(anchor='w',pady=(2,10))
        tabs=ttk.Notebook(outer); tabs.pack(fill='both',expand=True)
        paths_host=ttk.Frame(tabs,style='Root.TFrame'); behavior_host=ttk.Frame(tabs,style='Root.TFrame'); player_host=ttk.Frame(tabs,style='Root.TFrame')
        tabs.add(paths_host,text='路径与 Catalog'); tabs.add(behavior_host,text='下载与提取'); tabs.add(player_host,text='播放器选项')
        paths=self._scrollable_page(paths_host); behavior=self._scrollable_page(behavior_host); player=self._scrollable_page(player_host)

        def path_row(parent,row,label,var,kind='folder',filetypes=None):
            ttk.Label(parent,text=label,style='Card.TLabel').grid(row=row,column=0,sticky='w',pady=6)
            ttk.Entry(parent,textvariable=var).grid(row=row,column=1,sticky='ew',padx=(10,8),pady=6)
            if kind=='catalog':
                cmd=lambda:self._choose_path_into(var,folder=False,title='选择 catalog_1.bin',filetypes=[('Catalog','*.bin'),('所有文件','*.*')])
            else:
                cmd=lambda:self._choose_path_into(var,folder=True,title=label)
            ttk.Button(parent,text='浏览…',command=cmd).grid(row=row,column=2,pady=6)
        for frm in (paths,): frm.columnconfigure(1,weight=1)
        path_row(paths,0,'播放器项目根目录',self.project_var)
        path_row(paths,1,'本地 Catalog 文件',self.catalog_var,'catalog')
        path_row(paths,2,'Bundle 下载缓存目录',self.raw_bundle_root_var)
        path_row(paths,3,'人物资源提取目录',self.asset_library_var)
        path_row(paths,4,'资源表输出目录',self.resource_table_root_var)
        ttk.Label(paths,text='完整 catalog_1.bin 下载地址',style='Card.TLabel').grid(row=5,column=0,sticky='w',pady=(14,5))
        ttk.Entry(paths,textvariable=self.catalog_url_var).grid(row=5,column=1,sticky='ew',padx=(10,8),pady=(14,5))
        ttk.Button(paths,text='解析地址',command=lambda:self._parse_catalog_url(show_error=True)).grid(row=5,column=2,pady=(14,5))
        actions=ttk.Frame(paths,style='Root.TFrame'); actions.grid(row=6,column=1,columnspan=2,sticky='w',padx=(10,8),pady=(4,4))
        ttk.Button(actions,text='下载并更新 Catalog',command=self.download_catalog_from_url).pack(side='left')
        self.probe_button=ttk.Button(actions,text='自动探测新版本',command=self.probe_catalog_version); self.probe_button.pack(side='left',padx=(8,0))
        self.probe_status_var=tk.StringVar(value='')

        probe=ttk.Frame(paths,style='Root.TFrame'); probe.grid(row=7,column=0,columnspan=3,sticky='w',pady=(4,0))
        ttk.Label(probe,text='探测范围',style='Card.TLabel').pack(side='left')
        ttk.Label(probe,text='起始',style='Muted.TLabel').pack(side='left',padx=(10,3))
        ttk.Entry(probe,textvariable=self.probe_start_var,width=9).pack(side='left')
        ttk.Label(probe,text='结束',style='Muted.TLabel').pack(side='left',padx=(8,3))
        ttk.Entry(probe,textvariable=self.probe_end_var,width=9).pack(side='left')
        ttk.Label(probe,text='跨度',style='Muted.TLabel').pack(side='left',padx=(8,3))
        ttk.Spinbox(probe,from_=10,to=2000,increment=50,textvariable=self.probe_span_var,width=6).pack(side='left')
        ttk.Label(probe,text='并发段数',style='Muted.TLabel').pack(side='left',padx=(8,3))
        ttk.Spinbox(probe,from_=1,to=8,textvariable=self.probe_segments_var,width=4).pack(side='left')
        ttk.Label(probe,text='结束留空＝起始+跨度',style='Muted.TLabel').pack(side='left',padx=(10,0))

        ttk.Label(paths,textvariable=self.probe_status_var,style='Muted.TLabel',wraplength=760).grid(row=8,column=0,columnspan=3,sticky='w',pady=(2,0))
        ttk.Label(paths,textvariable=self.catalog_url_status_var,style='Muted.TLabel',wraplength=760).grid(row=9,column=0,columnspan=3,sticky='w',pady=(5,0))

        ttk.Label(behavior,text='下载线程数（1–64）',style='Card.TLabel').grid(row=0,column=0,sticky='w',pady=(4,9))
        ttk.Spinbox(behavior,from_=1,to=64,textvariable=self.download_workers_var,width=8).grid(row=0,column=1,sticky='w',pady=(4,9))
        ttk.Checkbutton(behavior,text='指定 Bundle 下载时按原目录提取（人物模式始终走合成提取）',variable=self.extract_original_var).grid(row=1,column=0,columnspan=2,sticky='w',pady=7)
        ttk.Checkbutton(behavior,text='人物资源提取时追踪并补齐剧情引用的公共背景 / BGM / SE',variable=self.include_common_var).grid(row=2,column=0,columnspan=2,sticky='w',pady=7)
        ttk.Label(behavior,text='L2D 红色块绿色阈值 G（0–64，默认 48）',style='Card.TLabel').grid(row=3,column=0,sticky='w',pady=(8,5))
        ttk.Spinbox(behavior,from_=0,to=64,increment=1,textvariable=self.l2d_red_green_max_var,width=8).grid(row=3,column=1,sticky='w',pady=(8,5))
        ttk.Label(behavior,text='L2D 红色块蓝色阈值 B（0–40，默认 25）',style='Card.TLabel').grid(row=4,column=0,sticky='w',pady=(0,5))
        ttk.Spinbox(behavior,from_=0,to=40,increment=1,textvariable=self.l2d_red_blue_max_var,width=8).grid(row=4,column=1,sticky='w',pady=(0,5))
        ttk.Label(behavior,text='仅对 L2D 模型引用的贴图执行：R>=250、G 不大于绿色阈值、B 不大于蓝色阈值的像素设为透明。默认 48/25 覆盖 FF0000、FF0018、FF2D00 这一族，同时不会吃掉 255,86,41 这类正常红橙美术色。',style='CardMuted.TLabel',wraplength=760).grid(row=5,column=0,columnspan=3,sticky='w',pady=(0,8))
        ttk.Label(behavior,text='资源表固定自动保存：每次 Catalog 更新覆盖当前表，并覆盖生成新增资源表；不保留历史备份。',style='CardMuted.TLabel',wraplength=760).grid(row=6,column=0,columnspan=3,sticky='w',pady=(8,5))
        ttk.Label(behavior,text='资源表字段不包含 Hash 和扩展名。',style='CardMuted.TLabel').grid(row=7,column=0,columnspan=3,sticky='w')

        netbox=ttk.Frame(behavior,style='Card.TFrame',padding=10); netbox.grid(row=8,column=0,columnspan=3,sticky='ew',pady=(14,4))
        ttk.Label(netbox,text='下载代理（留空则自动读取系统代理；格式 127.0.0.1:7890）',style='Card.TLabel').grid(row=0,column=0,sticky='w')
        ttk.Entry(netbox,textvariable=self.proxy_var,width=30).grid(row=1,column=0,sticky='w',pady=(4,6))
        ttk.Button(netbox,text='检测下载通道',command=self.check_download_channel).grid(row=1,column=1,sticky='w',padx=(10,0),pady=(4,6))
        ttk.Label(netbox,textvariable=self.net_status_var,style='CardMuted.TLabel',wraplength=740,justify='left').grid(row=2,column=0,columnspan=2,sticky='w')
        behavior.columnconfigure(0,weight=1)
        self._refresh_net_status()

        chk=ttk.Checkbutton(player,text='播放器资源处理后自动更新索引',variable=self.auto_index_var); chk.grid(row=0,column=0,sticky='w',pady=(4,10))
        ttk.Label(player,text='播放器根目录需包含 data_r18_all；独立人物资源提取不依赖此目录。',style='CardMuted.TLabel',wraplength=760).grid(row=1,column=0,sticky='w')

        bottom=ttk.Frame(outer,style='Root.TFrame'); bottom.pack(fill='x',pady=(10,0))
        ttk.Button(bottom,text='保存设置',style='Accent.TButton',command=lambda:self._save_settings_window(win)).pack(side='right')
        ttk.Button(bottom,text='关闭',command=win.destroy).pack(side='right',padx=(0,8))
        # Wire the wheel after every widget exists: the settings forms are taller
        # than the window, and Tk clips instead of scrolling on its own.
        for page in (paths,behavior,player):
            self._bind_page_wheel(page)
        self._parse_catalog_url(show_error=False)

    def _save_settings_window(self,win):
        parsed=self._parse_catalog_url(show_error=False)
        if not parsed:
            messagebox.showwarning('Catalog 地址','请输入完整有效的 catalog_1.bin 下载地址，或修正地址后再保存。',parent=win)
            return
        try:
            workers=int(self.download_workers_var.get())
            if not 1<=workers<=64: raise ValueError
        except Exception:
            messagebox.showwarning('线程数无效','下载线程数范围为 1–64。',parent=win); return
        try:
            red_blue_max=int(self.l2d_red_blue_max_var.get())
            if not 0<=red_blue_max<=40: raise ValueError
        except Exception:
            messagebox.showwarning('L2D 红色块阈值无效','B 阈值范围为 0–40，默认值为 25。',parent=win); return
        try:
            red_green_max=int(self.l2d_red_green_max_var.get())
            if not 0<=red_green_max<=64: raise ValueError
        except Exception:
            messagebox.showwarning('L2D 红色块阈值无效','G 阈值范围为 0–64，默认值为 48。',parent=win); return
        self._save_config()
        self.resource_table_summary_var.set(f'资源表目录：{self._resolve_configured_path(self.resource_table_root_var.get(),TOOL_DIR/"resource_tables")}')
        win.destroy()
        self._append('[设置] 已保存，后续任务将使用新配置。\n','ok')

    def check_download_channel(self):
        """Probe the CDN so the TLS-fingerprint state is visible before a big job."""
        url=self.catalog_url_var.get().strip()
        try: parsed=parse_catalog_url(url)
        except Exception: parsed=None
        if not parsed:
            self.net_status_var.set('先填写完整的 catalog_1.bin 地址，再检测。'); return
        self.proxy_var.set(self.proxy_var.get().strip())
        net_fetch.set_proxy(self.proxy_var.get().strip() or None)
        self.net_status_var.set('正在检测（会依次尝试 Safari / Firefox / Chrome 的 TLS 指纹）…')
        probe_url=parsed['base_url']+'catalog_1.bin'
        def work():
            try:
                resp=net_fetch.open_stream(probe_url,headers={'Accept-Encoding':'identity'},timeout=40)
                try: first=next(iter(resp.iter_content(4096)),b'')
                finally:
                    try: resp.close()
                    except Exception: pass
                status=resp.status_code
                text=(f'可用。TLS 指纹={net_fetch.active_impersonate() or "未探测"}，'
                      f'代理={net_fetch.system_proxy() or "直连"}，HTTP {status}，首包 {len(first)}B。')
            except Exception as exc:
                text=f'不可用：{exc}。检查代理是否在运行，或换一条网络再试。'
            self.log_queue.put(('__net_probe__',text))
        threading.Thread(target=work,daemon=True).start()

    def _refresh_net_status(self):
        try:
            self.net_status_var.set('当前通道：'+net_fetch.describe())
        except Exception:
            pass

    def choose_asset_library(self):
        current=Path(self.asset_library_var.get() or 'catalog_asset_library').expanduser()
        if not current.is_absolute(): current=TOOL_DIR/current
        p=filedialog.askdirectory(title='选择资源提取目录',initialdir=str(current))
        if p:
            self.asset_library_var.set(p); self._save_config()

    def open_asset_library(self):
        path=self._resolve_configured_path(self.asset_library_var.get(),TOOL_DIR/'catalog_asset_library')
        path.mkdir(parents=True,exist_ok=True)
        self.open_path(path)

    def _resource_filter_changed(self, *_args):
        if self.resource_filter_job:
            try: self.after_cancel(self.resource_filter_job)
            except Exception: pass
        self.resource_filter_job=self.after(250,self._apply_resource_filter)

    def _reset_resource_filter(self):
        self.resource_query_var.set('')
        self.resource_kind_var.set('全部类型')
        self.resource_scope_var.set('全部范围')
        if hasattr(self,'resource_extract_var'): self.resource_extract_var.set('全部')
        if hasattr(self,'resource_character_filter_var'): self.resource_character_filter_var.set('全部人物')
        self._apply_resource_filter()

    def _load_resource_table_on_startup(self):
        table_dir=self._resolve_configured_path(self.resource_table_root_var.get(), TOOL_DIR/'resource_tables')
        # Build an initial baseline only once. Ordinary app starts refresh the current
        # table/download status but do not erase the last Catalog-update delta report.
        self.load_resource_table(save_delta=not (table_dir/'资源表.json').is_file())

    def load_resource_table(self, save_delta=True):
        cat=Path(self.catalog_var.get().strip()).expanduser()
        if not cat.is_absolute(): cat=TOOL_DIR/cat
        if not cat.is_file():
            self.resource_status_var.set(f'找不到 Catalog：{cat}。请打开“设置”，填写完整地址并点击“下载并更新 Catalog”。')
            return
        if getattr(self,'resource_loading',False): return
        self.resource_loading=True
        self.resource_load_button.configure(state='disabled')
        self.resource_status_var.set(f'正在解析 Catalog：{cat.name} …')
        import threading
        table_dir=self._resolve_configured_path(self.resource_table_root_var.get(), TOOL_DIR/'resource_tables')
        bundle_dir=self._resolve_configured_path(self.raw_bundle_root_var.get(), TOOL_DIR/'raw_bundles')
        threading.Thread(target=self._resource_load_worker,args=(cat,table_dir,bundle_dir,bool(save_delta)),daemon=True).start()

    def _resource_load_worker(self,cat,table_dir,bundle_dir,save_delta=True):
        try:
            records=build_catalog_records(cat, cache_dir=bundle_dir)
            saved=save_resource_tables(records,table_dir,cat,update_delta=save_delta)
            self.log_queue.put(('__resource_loaded__',records,None,str(cat),saved))
        except Exception as exc:
            self.log_queue.put(('__resource_loaded__',[],str(exc),str(cat),None))

    def _apply_resource_filter(self):
        self.resource_filter_job=None
        if not hasattr(self,'resource_tree'): return
        self._capture_visible_resource_selection()
        query=self.resource_query_var.get().strip().lower()
        kind=self.resource_kind_var.get()
        scope=self.resource_scope_var.get()
        cid_filter=self.resource_character_filter_var.get().strip() if hasattr(self,'resource_character_filter_var') else ''
        if cid_filter in ('','全部人物'): cid_filter=''
        extract_state=self.resource_extract_var.get() if hasattr(self,'resource_extract_var') else '全部'
        self.extracted_character_ids=self._extracted_character_ids()
        filtered=[]
        for record in self._resource_source_records():
            if kind not in ('','全部类型') and record['kind']!=kind: continue
            if scope not in ('','全部范围') and record['scope']!=scope: continue
            if cid_filter:
                chars=str(record.get('character_ids','')).split()
                stories=str(record.get('story_ids','')).split()
                if cid_filter not in chars and not any(s.startswith(cid_filter) for s in stories): continue
            if extract_state=='已提取' and self._extract_state_text(record)!='已提取': continue
            if extract_state=='未提取' and self._extract_state_text(record)=='已提取': continue
            if query:
                hay=' '.join(str(record.get(k,'')) for k in ('name','kind','base_kind','scope','family','character_ids','story_ids','source_path','token')).lower()
                if query not in hay: continue
            filtered.append(record)
        self.resource_filtered_records=filtered
        self.resource_page_index=0
        self._render_resource_page()

    def _render_resource_page(self):
        self._capture_visible_resource_selection()
        self._rendering_resource_tree=True
        for item in self.resource_tree.get_children(''):
            self.resource_tree.delete(item)
        self.resource_iid_to_record.clear()
        self.resource_render_index=0
        self.resource_render_generation+=1
        gen=self.resource_render_generation
        total=len(self.resource_filtered_records)
        page_count=max(1,(total+self.resource_page_size-1)//self.resource_page_size)
        self.resource_page_index=max(0,min(self.resource_page_index,page_count-1))
        start=self.resource_page_index*self.resource_page_size
        end=min(start+self.resource_page_size,total)
        self.resource_page_records=self.resource_filtered_records[start:end]
        self.resource_page_var.set(f'第 {self.resource_page_index+1} / {page_count} 页')
        self.resource_status_var.set(f'{self._resource_scope_label()}总计 {len(self._resource_source_records()):,} 条；当前筛选 {total:,} 条；本页 {len(self.resource_page_records):,} 条。')
        self._insert_resource_batch(gen)

    def _change_resource_page(self, delta):
        total=len(self.resource_filtered_records)
        page_count=max(1,(total+self.resource_page_size-1)//self.resource_page_size)
        wanted=self.resource_page_index+int(delta)
        if 0<=wanted<page_count:
            self.resource_page_index=wanted
            self._render_resource_page()

    def _insert_resource_batch(self,generation):
        if generation!=self.resource_render_generation: return
        end=min(self.resource_render_index+250,len(self.resource_page_records))
        cols=('name','kind','character_ids','story_ids','downloaded','extracted')
        base_idx=self.resource_page_index*self.resource_page_size
        extracted=self.extracted_character_ids
        for local_idx in range(self.resource_render_index,end):
            rec=self.resource_page_records[local_idx]
            global_idx=base_idx+local_idx
            iid=f'resource_{global_idx}'
            vals=tuple(rec.get(c,'') for c in cols[:5])+(self._extract_state_text(rec,extracted),)
            self.resource_tree.insert('','end',iid=iid,values=vals)
            self.resource_iid_to_record[iid]=rec
            if rec.get('name') in self.resource_selected_names:
                self.resource_tree.selection_add(iid)
        self.resource_render_index=end
        if end<len(self.resource_page_records):
            self.resource_render_after=self.after(1,lambda:self._insert_resource_batch(generation))
        else:
            self._rendering_resource_tree=False
            self.resource_status_var.set(f'{self._resource_scope_label()}总计 {len(self._resource_source_records()):,} 条；筛选匹配 {len(self.resource_filtered_records):,} 条；当前第 {self.resource_page_index+1} 页显示 {len(self.resource_page_records):,} 条。')
            self.resource_render_after=None
            self._update_selected_count()

    def _resource_row_double_click(self,event):
        iid=self.resource_tree.identify_row(event.y)
        if not iid: return
        rec=self.resource_iid_to_record.get(iid)
        if rec:
            self.resource_detail_var.set('名称：'+str(rec.get('name',''))+'  |  类型：'+str(rec.get('kind',''))+'  |  路径推断：'+str(rec.get('source_path','')))
            self.resource_tree.selection_set(iid)
            self.resource_tree.focus(iid)

    def _extract_state_text(self,rec,extracted_ids=None):
        """Human-readable extraction state for one catalog row."""
        cid=(rec.get('character_ids','') or '').split()
        if not cid: return '—'
        ids=extracted_ids if extracted_ids is not None else self.extracted_character_ids
        if any(c in ids for c in cid): return '已提取'
        return '未提取'

    def _capture_visible_resource_selection(self):
        if not hasattr(self,'resource_tree') or self._rendering_resource_tree:
            return
        current_names={r.get('name','') for r in getattr(self,'resource_page_records',[]) if r.get('name')}
        selected_names=set()
        for iid in self.resource_tree.selection():
            rec=self.resource_iid_to_record.get(iid)
            if rec and rec.get('name'):
                selected_names.add(rec['name'])
        self.resource_selected_names.difference_update(current_names)
        self.resource_selected_names.update(selected_names)
        self._update_selected_count()

    def _resource_selection_changed(self,_event=None):
        if not self._rendering_resource_tree:
            self._capture_visible_resource_selection()
        if hasattr(self,'resource_detail_var'):
            selected=self.resource_tree.selection() if hasattr(self,'resource_tree') else ()
            rec=self.resource_iid_to_record.get(selected[0]) if selected else None
            if rec:
                self.resource_detail_var.set('名称：'+str(rec.get('name',''))+'  |  类型：'+str(rec.get('kind',''))+'  |  范围：'+str(rec.get('scope',''))+'  |  人物ID：'+str(rec.get('character_ids',''))+'  |  剧情ID：'+str(rec.get('story_ids',''))+'  |  路径推断：'+str(rec.get('source_path','')))
            else:
                self.resource_detail_var.set('选择资源行后显示完整 Bundle 名称、推断路径与关联信息。')

    def quick_select_character_core(self):
        """Select only resources useful for the character export pipeline."""
        self._capture_visible_resource_selection()
        wanted=[]
        for rec in self.resource_filtered_records:
            kind=str(rec.get('kind','')).lower()
            name=str(rec.get('name','')).lower()
            if any(token in kind for token in ('l2d','live2d','立绘','stand','spine')) or any(token in name for token in ('charastand','l2d','live2d','general-spine','dotnovelcharaicon')):
                wanted.append(rec.get('name',''))
        self.resource_selected_names.update(x for x in wanted if x)
        self._render_keeping_selection()

    def _update_selected_count(self):
        if hasattr(self,'selected_resource_count_var'):
            self.selected_resource_count_var.set(f'已选 {len(self.resource_selected_names):,} 项（可跨页累积）')

    def select_current_resource_page(self):
        self._rendering_resource_tree=True
        for iid,rec in list(self.resource_iid_to_record.items()):
            self.resource_tree.selection_add(iid)
            if rec.get('name'):
                self.resource_selected_names.add(rec['name'])
        self._rendering_resource_tree=False
        self._update_selected_count()

    def clear_resource_selection(self):
        self.resource_selected_names.clear()
        self._rendering_resource_tree=True
        try: self.resource_tree.selection_remove(*self.resource_tree.selection())
        finally: self._rendering_resource_tree=False
        self._update_selected_count()

    def _selected_resource_names(self):
        self._capture_visible_resource_selection()
        if self.resource_selected_names:
            return sorted(self.resource_selected_names)
        records=[]
        for iid in self.resource_tree.selection():
            rec=self.resource_iid_to_record.get(iid)
            if rec: records.append(rec)
        return list(dict.fromkeys(r['name'] for r in records))

    def _run_catalog_resource_job(self,names=None,character_id=''):
        parsed=self._parse_catalog_url(show_error=True)
        if not parsed: return
        cat=Path(self.catalog_var.get().strip()).expanduser()
        if not cat.is_absolute(): cat=TOOL_DIR/cat
        if not cat.is_file():
            messagebox.showwarning('缺少 Catalog',f'找不到：\n{cat}\n请先下载或选择有效的 Catalog。'); return
        output=Path(self.asset_library_var.get().strip() or (TOOL_DIR/'catalog_asset_library')).expanduser()
        if not output.is_absolute(): output=TOOL_DIR/output
        raw=self._resolve_configured_path(self.raw_bundle_root_var.get(), TOOL_DIR/'raw_bundles')
        cmd=self._py('catalog_asset_tool.py','--catalog',cat,'--base-url',parsed['base_url'],'--output',raw,'--export-root',output,'--workers',str(self._io_workers()))
        if character_id:
            cmd += ['--character-id',character_id]
        else:
            if not names: return messagebox.showwarning('没有选择资源','请先选中资源行，或调整筛选条件。')
            runtime_dir().mkdir(parents=True,exist_ok=True)
            name_file=runtime_dir()/'catalog_selected_names.json'
            name_file.write_text(json.dumps({'names':list(names)},ensure_ascii=False,indent=2),encoding='utf-8')
            cmd += ['--names-file',name_file]
        # Character mode extracts metadata only (TextAsset scripts) to resolve story
        # dependencies; nothing is written under the library from this step. The
        # conversion stage below produces <library>/<character_id>/... exclusively.
        if not character_id and not self.extract_original_var.get():
            cmd.append('--no-extract')
        if not self.include_common_var.get(): cmd.append('--no-common')
        self._save_config()
        commands=[(cmd,{0})]
        if character_id:
            manifest=raw/'.dot_runtime'/('manifest_character_'+character_id+'.json')
            pipeline_cmd=self._py('run_character_conversion.py','--manifest',manifest,'--raw-dir',raw,'--output-root',output,'--base-url',parsed['base_url'],'--workers',str(self._io_workers()),'--red-blue-max',str(max(0,min(40,int(self.l2d_red_blue_max_var.get())))),'--red-green-max',str(max(0,min(64,int(self.l2d_red_green_max_var.get())))))
            commands.append((pipeline_cmd,{0}))
        label=(f'人物 {character_id} 关联资源下载、提取与转换' if character_id else f'指定 Bundle 下载 {len(names)} 项')
        self.run_commands(commands,label,callback=lambda:self.load_resource_table(save_delta=False))

    def download_selected_resources(self):
        names=self._selected_resource_names()
        if not names: return messagebox.showwarning('没有选择资源','在资源表中选中一项或多项后再下载。')
        self._run_catalog_resource_job(names=names)

    def download_filtered_resources(self):
        names=[r['name'] for r in self.resource_filtered_records]
        if not names: return messagebox.showwarning('没有匹配资源','请先加载 Catalog 并设置筛选条件。')
        if not messagebox.askyesno('下载筛选结果',f'当前筛选匹配 {len(names):,} 个 Bundle。将逐一下载'+('并按原目录提取。' if self.extract_original_var.get() else '（不提取，只入缓存）。')+'\n\n继续吗？'):
            return
        self._run_catalog_resource_job(names=names)

    def download_character_resources(self):
        cid=self.resource_character_var.get().strip()
        if not re.fullmatch(r'\d{9}',cid):
            return messagebox.showwarning('人物特征 ID 无效','请输入 9 位数字人物特征 ID，例如 100101000。')
        try:
            matches,story_ids=character_bundle_names([r['name'] for r in self.resource_records],cid)
        except Exception as exc:
            return messagebox.showwarning('人物资源检索失败',str(exc))
        if not matches:
            return messagebox.showinfo('未找到资源',f'Catalog 中没有找到人物 {cid} 的可识别资源。')
        text=f'人物特征 ID：{cid}\n初步匹配 Bundle：{len(matches):,}\n关联剧情 ID：{len(story_ids):,}\n\n'
        text+='将下载该人物的立绘、剧情脚本、Live2D 与语音，并把合成好的立绘和剧情 L2D 输出到 <资源库>/'+cid+'/。\n不会写出 Unity 原始目录，也不会重复保存 bundle。\n'
        text+='\n继续吗？'
        if not messagebox.askyesno('获取并提取该人物',text): return
        self.character_extract_var.set(f'正在处理人物 {cid}：下载 → 合成立绘 → 输出剧情 L2D。')
        self._run_catalog_resource_job(character_id=cid)

    def choose_project(self):
        p=filedialog.askdirectory(title='选择播放器项目根目录',initialdir=self.project_var.get() or str(find_project_root(TOOL_DIR)))
        if p: self.project_var.set(p); self._save_config()

    def choose_catalog(self):
        p=filedialog.askopenfilename(title='选择 catalog_1.bin',filetypes=[('Catalog','*.bin'),('All','*.*')],initialdir=str(Path(self.catalog_var.get()).parent if self.catalog_var.get() else TOOL_DIR))
        if p: self.catalog_var.set(p); self._save_config()

    def _validate(self, need_version=False, require_project=True):
        root=self._resolve_configured_path(self.project_var.get(), TOOL_DIR)
        if not root.exists():
            messagebox.showwarning('目录不存在',f'目录不存在：\n{root}'); return None
        if require_project and not (root/'data_r18_all').exists():
            messagebox.showwarning('项目目录不正确','此操作需要现有播放器项目，项目根目录至少应包含 data_r18_all。工具可放在根目录或其子文件夹中。'); return None
        cat=Path(self.catalog_var.get()).expanduser().resolve()
        if need_version:
            if not cat.is_file(): messagebox.showwarning('缺少 Catalog',f'找不到：\n{cat}'); return None
            # Accept a valid full Catalog URL as the source of the Bundle base URL;
            # the numeric version field is only required for legacy version-only mode.
            active_base = self._active_base_url() or getattr(self, 'catalog_base_url', '') or os.environ.get('DOT_CATALOG_BASE_URL', '').strip()
            if not active_base and not self.version_var.get().strip().isdigit():
                messagebox.showwarning('CDN 地址/版本号缺失','请填写完整的 catalog_1.bin 下载地址，或输入纯数字 CDN 版本号，例如 8374。')
                return None
        self._save_config(); return root

    def _env(self,root):
        e=os.environ.copy(); e['DOT_PROJECT_ROOT']=str(root); e['DOT_CATALOG']=str(Path(self.catalog_var.get()).expanduser().resolve()); e['DOT_IO_WORKERS']=str(self._io_workers()); e['DOT_CPU_WORKERS']=str(CPU_WORKERS); e['PYTHONUTF8']='1'; e['PYTHONIOENCODING']='utf-8'
        if getattr(self,'catalog_base_url',''): e['DOT_CATALOG_BASE_URL']=self.catalog_base_url
        return e

    def _active_base_url(self):
        try:
            parsed=parse_catalog_url(self.catalog_url_var.get())
            self.catalog_base_url=parsed['base_url']
            return parsed['base_url']
        except Exception:
            return ''

    def _ids(self):
        raw=self.ids_text.get('1.0','end').replace('，',',').replace('\n',',').replace(' ',',')
        return [x.strip() for x in raw.split(',') if x.strip()]

    def _py(self,name,*args): return [sys.executable,str(script_path(name)),*map(str,args)]

    def list_matches(self):
        root=self._validate(True,False); ids=self._ids()
        if not root or not ids: return messagebox.showwarning('缺少 ID','请输入至少一个 ID。')
        version=self.version_var.get().strip(); cat=self.catalog_var.get().strip()
        base=self._active_base_url()
        url_args=['--base-url',base] if base else ['--version',version]
        cmd=self._py('catalog_downloader.py',*ids,*url_args,'--catalog',cat,'--workers',str(self._io_workers()),'--list-only')
        self.run_commands([(cmd,{0,2})],f'并行检索 {len(ids)} 个 ID 的 Catalog 匹配')

    def download_ids(self,process):
        root=self._validate(True,False); ids=self._ids()
        if not root or not ids: return messagebox.showwarning('缺少 ID','请输入至少一个资源/人物/剧情 ID。')
        version=self.version_var.get().strip(); cat=self.catalog_var.get().strip(); raw=self._resolve_configured_path(self.raw_bundle_root_var.get(), TOOL_DIR/'raw_bundles'); cmds=[]
        manifest=runtime_dir()/'gui_download_manifest.json'
        base=self._active_base_url()
        url_args=['--base-url',base] if base else ['--version',version]
        dl=self._py('catalog_downloader.py',*ids,*url_args,'--catalog',cat,'--output',raw,'--manifest',manifest,'--workers',str(self._io_workers()))
        cmds.append((dl,{0}))
        if process:
            pipeline_args=['--base-url',base] if base else ['--version',version]
            cmds.append((self._py('run_pipeline.py','--manifest',manifest,*pipeline_args,'--workers',str(self._io_workers())),{0}))
        if process and self.auto_index_var.get(): cmds.append((self._py('maintenance_tool.py','--root',root,'--action','index'),{0}))
        self.run_commands(cmds,('下载并处理' if process else '仅下载')+f' {len(ids)} 个任务（统一缓存 / 并发 {self._io_workers()}）')

    def process_local(self):
        root=self._validate(True,False)
        if not root: return
        files=filedialog.askopenfilenames(title='选择 Unity Bundle',filetypes=[('Unity Bundle','*.bundle'),('All files','*.*')])
        if not files: return
        base=self._active_base_url()
        url_args=['--base-url',base] if base else ['--version',self.version_var.get().strip()]
        cmd=self._py('run_pipeline.py',*files,*url_args,'--workers',str(self._io_workers()))
        cmds=[(cmd,{0})]
        if self.auto_index_var.get(): cmds.append((self._py('maintenance_tool.py','--root',root,'--action','index'),{0}))
        self.run_commands(cmds,f'处理 {len(files)} 个本地 Bundle（统一缓存）')

    def _load_cached_audit_summary(self):
        try:
            self._refresh_audit(self.latest_audit_path,quiet=True)
        except Exception:
            pass

    def _audit_report_matches_root(self,path,root):
        try:
            d=json.loads(Path(path).read_text(encoding='utf-8-sig'))
            return Path(d.get('root','')).resolve()==Path(root).resolve()
        except Exception:
            return False

    def _invalidate_audit_cache(self,reason='资源结构已发生变化'):
        try:
            if self.latest_audit_path.exists(): self.latest_audit_path.unlink()
        except Exception:
            pass
        self.audit_summary_var.set(f'{reason}；请重新执行一次完整资源检查。')

    def audit_only(self):
        root=self._validate(False)
        if not root: return
        REPORT_DIR.mkdir(exist_ok=True); out=self.latest_audit_path
        self.run_commands([(self._py('resource_audit.py','--root',root,'--workers',str(self._io_workers()),'--output',out),{0,1})],'检查全部剧情资源',callback=lambda:self._refresh_audit(out))

    def audit_and_repair(self):
        root=self._validate(True)
        if not root: return
        REPORT_DIR.mkdir(exist_ok=True); report=self.latest_audit_path
        reuse=report.is_file() and self._audit_report_matches_root(report,root)
        reuse_text='将复用上一次完整检查结果，只定向复核其中有问题的剧情，不会重新扫描全部 story.json。' if reuse else '当前没有可复用的检查报告，将先执行一次完整检查。'
        if not messagebox.askyesno('自动补全缺失资源',reuse_text+'\n\n公共资源会先查现有多路径和公共池；剧情私有资源只下载/处理缺失类型对应的 Bundle。\n\n继续吗？'): return
        cmds=[]
        if not reuse:
            cmds.append((self._py('resource_audit.py','--root',root,'--workers',str(self._io_workers()),'--output',report),{0,1}))
        base=self._active_base_url()
        url_args=['--base-url',base] if base else ['--version',self.version_var.get().strip()]
        cmds.append((self._py('resource_repair.py','--root',root,*url_args,'--report',report,'--output',report,'--workers',str(self._io_workers())),{0,1}))
        title='复用上次检查结果并自动修复' if reuse else '检查并自动补全缺失资源'
        self.run_commands(cmds,title,callback=lambda:self._refresh_audit(report))

    def _refresh_audit(self,path,quiet=False):
        try:
            d=json.loads(Path(path).read_text(encoding='utf-8-sig'))
            root=self._resolve_configured_path(self.project_var.get(), TOOL_DIR)
            if Path(d.get('root','')).resolve()!=root:
                if not quiet: self.audit_summary_var.set('检查报告属于其他项目，不能复用。')
                return False
            kinds='，'.join(f'{k}:{v}' for k,v in sorted((d.get('byKind') or {}).items())) or '无'
            when=str(d.get('generatedAt') or '')
            suffix=f' | {when}' if when else ''
            self.audit_summary_var.set(f"可复用检查结果：剧情 {d.get('stories',0)} | 缺失 {d.get('issueCount',0)} | {kinds}{suffix}")
            return True
        except Exception as exc:
            if not quiet: self.audit_summary_var.set(f'报告读取失败：{exc}')
            return False

    def _catalog_file(self):
        cat=Path(self.catalog_var.get()).expanduser().resolve()
        if not cat.is_file():
            messagebox.showwarning('缺少 Catalog',f'找不到：\n{cat}')
            return None
        return cat

    def full_story_scan(self):
        root=self._validate(False)
        if not root: return
        cat=self._catalog_file()
        if not cat: return
        REPORT_DIR.mkdir(exist_ok=True)
        out=REPORT_DIR/'catalog_story_mapping.json'
        cmd=self._py('full_story_sync.py','--root',root,'--catalog',cat,'--scan-only','--output',out)
        self.run_commands([(cmd,{0,1})],'扫描 Catalog 全量剧情映射',callback=lambda:self._refresh_full_story(out))

    def full_story_repair(self):
        root=self._validate(True)
        if not root: return
        cat=self._catalog_file()
        if not cat: return
        if not messagebox.askyesno(
            '全量补充缺失剧情',
            '将先按“角色 ID → 剧情 ID”建立 Catalog 映射，再与本地 story.json 对比。\n\n'
            '只下载缺失剧情对应的剧本、Voice/BGV、Live2D、缩略图，并检查/补齐人物立绘；已有完整剧情不会重复下载。剧情解析后还会自动恢复 story 中引用的 BG/BGM/SE，并更新全部索引。\n\n'
            '首次执行可能需要下载较多资源，是否继续？'
        ): return
        REPORT_DIR.mkdir(exist_ok=True)
        out=REPORT_DIR/'full_story_supplement.json'
        base=self._active_base_url()
        url_args=['--base-url',base] if base else ['--version',self.version_var.get().strip()]
        cmd=self._py(
            'full_story_sync.py','--root',root,'--catalog',cat,*url_args,
            '--download-workers',str(self._io_workers()),'--output',out
        )
        self.run_commands([(cmd,{0})],'全量补充缺失剧情',callback=lambda:(self._refresh_full_story(out),self._invalidate_audit_cache('已补充新的剧情资源')))

    def _refresh_full_story(self,path):
        try:
            d=json.loads(Path(path).read_text(encoding='utf-8-sig'))
            st=d.get('stats') or {}
            self.full_story_summary_var.set(
                f"角色 {st.get('characters',0)} | Catalog 剧情 {st.get('catalogStories',0)} | "
                f"缺剧情 {st.get('missingStories',0)} | 缺立绘 {st.get('missingStandVariants',0)} | 缺缩略图 {st.get('missingThumbs',0)}"
            )
        except Exception as exc:
            self.full_story_summary_var.set(f'报告读取失败：{exc}')

    def maintenance(self,action):
        root=self._validate(False)
        if not root: return
        if action=='pool_only' and not messagebox.askyesno('仅保留公共池','此操作会删除与公共池 SHA-256 完全相同的旧 BGM/SE 副本，并清理空目录；冲突文件不会删除。完成后会强制同步索引。\n\n继续吗？'): return
        cmd=self._py('maintenance_tool.py','--root',root,'--action',action)
        self.run_commands([(cmd,{0})],{'index':'更新全部索引','report':'扫描重复资源','pool':'建立公共池','link':'硬链接去重','pool_only':'仅保留公共池'}[action])

    def run_commands(self,commands,title,callback=None):
        if self.running: return messagebox.showinfo('任务正在运行','请等待当前任务结束，或在“运行日志”页停止任务。')
        selected=self.workspace_tabs.select()
        self.job_workspace='assets' if selected==str(self.extract_workspace) else 'player'
        self.running=True; self.status_var.set(title); self.busy.start(12)
        if self.job_workspace=='assets': self.asset_tabs.select(self.asset_log_tab)
        else: self.player_tabs.select(self.log_tab)
        self.progress_value.set(0); self.progress_percent_var.set('0%')
        self.progress_stage_var.set(title); self.progress_detail_var.set('正在启动任务…')
        self._append(f'\n=== {title} ===\n','info')
        root=self._resolve_configured_path(self.project_var.get(), TOOL_DIR)
        if not root.exists(): root=TOOL_DIR
        env=self._env(root)
        threading.Thread(target=self._worker,args=(commands,root,env,callback,title),daemon=True).start()

    def _worker(self,commands,root,env,callback,title):
        overall=0
        total_cmds=max(1,len(commands))
        try:
            for ci,(cmd,ok_codes) in enumerate(commands,1):
                coarse_start=(ci-1)*100/total_cmds
                self.log_queue.put(('__progress__',{'percent':coarse_start,'stage':title,'detail':f'执行步骤 {ci}/{total_cmds}'}))
                self.log_queue.put(('info','> '+subprocess.list2cmdline(cmd)+'\n'))
                flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
                child_env=dict(env); child_env['PYTHONUNBUFFERED']='1'
                self.proc=subprocess.Popen(cmd,cwd=root,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',bufsize=1,creationflags=flags,env=child_env)
                assert self.proc.stdout is not None
                for line in self.proc.stdout:
                    if line.startswith('@@DOT_PROGRESS\t'):
                        try:
                            payload=json.loads(line.split('\t',1)[1])
                            self.log_queue.put(('__progress__',payload))
                            continue
                        except Exception:
                            pass
                    up=line.upper(); tag='error' if ('[FAIL' in up or '[ERROR' in up or 'TRACEBACK' in up) else ('ok' if ('[OK]' in up or '[DONE]' in up or 'COMPLETE' in up or '[AUDIT AFTER]' in up) else '')
                    self.log_queue.put((tag,line))
                code=self.proc.wait(); self.proc=None
                if code not in ok_codes:
                    overall=code or 1; break
                self.log_queue.put(('__progress__',{'percent':ci*100/total_cmds,'stage':title,'detail':f'步骤 {ci}/{total_cmds} 完成'}))
        except Exception as exc:
            overall=1; self.log_queue.put(('error',f'[ERROR] {exc}\n'))
        self.log_queue.put(('__done__',overall,callback))

    def stop_task(self):
        if self.proc:
            try: self.proc.terminate(); self._append('[INFO] 已请求停止当前子进程。\n','info')
            except Exception as exc: self._append(f'[ERROR] {exc}\n','error')

    def _clear_log(self, target='log'):
        widget=getattr(self,target,None)
        if widget is not None:
            widget.delete('1.0','end')

    def _append(self,text,tag=''):
        target='asset_log' if getattr(self,'job_workspace','player')=='assets' else 'log'
        widget=getattr(self,target,None) or getattr(self,'log',None)
        if widget is None:
            return
        widget.insert('end',text,tag if tag else None)
        widget.see('end')

    def _drain(self):
        self._drain_after_id=None
        try:
            while True:
                item=self.log_queue.get_nowait()
                if item[0]=='__done__':
                    code,cb=item[1],item[2]; self.running=False; self.busy.stop(); self.status_var.set('完成' if code==0 else f'结束（代码 {code}）')
                    if self.job_workspace=='assets': self.character_extract_var.set('就绪：输入 9 位人物特征 ID 后可直接获取并提取该人物。' if code==0 else f'上一次人物任务结束（代码 {code}），详情见提取任务日志。')
                    if code==0:
                        self.progress_value.set(100); self.progress_percent_var.set('100%'); self.progress_stage_var.set('完成')
                        if self.progress_detail_var.get() in ('正在启动任务…',''):
                            self.progress_detail_var.set('任务已完成。')
                    else:
                        self.progress_stage_var.set(f'结束（代码 {code}）')
                    self._append('=== 完成 ===\n' if code==0 else f'=== 结束：{code} ===\n','ok' if code==0 else 'error')
                    if cb and code==0:
                        try: cb()
                        except Exception as exc: self._append(f'[WARN] 完成回调失败: {exc}\n','error')
                    elif cb and code!=0:
                        self._append('[WARN] 任务未成功结束，已跳过完成回调，未刷新资源表。\n','error')
                elif item[0]=='__net_probe__':
                    text=str(item[1] or '')
                    self.net_status_var.set(text)
                    self._append(f'[网络] {text}\n','ok' if text.startswith('可用') else 'error')
                elif item[0]=='__probe_step__':
                    version,kind,index,total=item[1],item[2],item[3],item[4]
                    mark={'hit':'命中','miss':'无','error':'异常'}.get(kind,kind)
                    self.probe_status_var.set(f'正在探测 {index}/{total}：版本 {version} → {mark}')
                elif item[0]=='__probe_done__':
                    self._finish_probe(item[1],item[2])
                elif item[0]=='__resource_loaded__':
                    self.resource_loading=False
                    try: self.resource_load_button.configure(state='normal')
                    except Exception: pass
                    records=item[1] or []; err=item[2]; catalog_name=item[3]; saved=item[4] if len(item)>4 else None
                    if err:
                        self.resource_status_var.set(f'Catalog 解析失败：{err}')
                        self._append(f'[ERROR] Catalog 解析失败：{err}\n','error')
                    else:
                        self.resource_records=records
                        self.resource_selected_names.intersection_update({r.get('name','') for r in records})
                        kinds=sorted({r.get('kind','') for r in records if r.get('kind')})
                        if hasattr(self,'resource_kind_combo'):
                            self.resource_kind_combo.configure(values=['全部类型']+kinds)
                        if self.resource_kind_var.get() not in (['全部类型']+kinds): self.resource_kind_var.set('全部类型')
                        self._load_added_table()
                        self._refresh_resource_kind_values()
                        self._apply_resource_filter()
                        if saved:
                            if saved.get('delta_updated'):
                                desc=('首次建表' if saved.get('initial') else '本次新增')
                                self.resource_table_summary_var.set(f"资源表已自动覆盖保存：{saved['count']:,} 条；{desc} {saved['added_count']:,} 条。目录：{saved['table_dir']}")
                            else:
                                self.resource_table_summary_var.set(f"资源表已自动覆盖保存：{saved['count']:,} 条；保留上次新增资源清单。目录：{saved['table_dir']}")
                        self._append(f'[CATALOG TABLE] {catalog_name}: {len(records):,} 条资源记录\n','info')
                elif item[0]=='__progress__':
                    payload=item[1] or {}
                    try: pct=max(0.0,min(100.0,float(payload.get('percent',0))))
                    except Exception: pct=0.0
                    self.progress_value.set(pct); self.progress_percent_var.set(f'{pct:.0f}%')
                    stage=str(payload.get('stage') or '处理中'); detail=str(payload.get('detail') or '')
                    cur=payload.get('current'); total=payload.get('total')
                    if cur is not None and total is not None:
                        detail=(detail+'  ' if detail else '')+f'[{cur}/{total}]'
                    self.progress_stage_var.set(stage); self.progress_detail_var.set(detail or '处理中…')
                else: self._append(item[1],item[0])
        except queue.Empty: pass
        try:
            if self.winfo_exists(): self._drain_after_id=self.after(80,self._drain)
        except tk.TclError:
            self._drain_after_id=None

    def open_path(self,path):
        p=Path(path); p.mkdir(parents=True,exist_ok=True) if p==REPORT_DIR else None
        try: os.startfile(p)
        except Exception: subprocess.Popen(['explorer',str(p)])

    def _close(self):
        self._save_config()
        for attr in ('_drain_after_id','_audit_after_id','_startup_resource_load_id','resource_filter_job','resource_render_after'):
            handle=getattr(self,attr,None)
            if handle:
                try: self.after_cancel(handle)
                except Exception: pass
                setattr(self,attr,None)
        self.destroy()

if __name__=='__main__':
    App().mainloop()
