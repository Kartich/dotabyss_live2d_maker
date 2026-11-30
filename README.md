# Dot 离线资源维护器

像素深渊（Dot Abyss）WebGL 版资源的离线维护工具：从官方 Catalog 下载 Bundle，解包 Unity 容器，
合成 Live2D 人物包，生成播放器可用的索引，并复核缺失资源。

## 启动

安装 Python 3.10 以上，然后：

```
python -m pip install -r requirements.txt
```

双击 `启动_Dot离线资源维护器.bat`。启动器用 pythonw 拉起界面，不残留命令行窗口，界面报错写入
`logs\gui_error.log`。

## 目录

| 路径 | 内容 |
| --- | --- |
| `启动_Dot离线资源维护器.bat` | 唯一启动入口 |
| `ui/` | `launch_gui.pyw` 无窗口启动器、`dot_maintainer.py` 主界面 |
| `core/` | 下载、解包、转换、索引、复核引擎脚本，彼此直接互相引用，需整体搬运 |
| `tools/` | 独立验证脚本，不参与界面运行 |
| `过渡脚本/` | 历史脚本留档，当前版本不调用 |
| `settings.json` | 运行配置，界面里改 |
| `catalog_1.bin` | 本地 Catalog，由在线更新写入 |
| `raw_bundles/` `catalog_asset_library/` `resource_tables/` `reports/` | 下载缓存与产物，不进仓库 |

## 两块功能

**播放器维护**：下载与处理、资源检查与自动修复、索引更新、公共 BGM/SE 整理、运行日志。

**独立人物资源提取**：完整 Catalog 资源表（关键字 / 人物 ID / 类别 / 范围 / 提取状态筛选）、
跨页多选指定下载、按 9 位人物特征 ID 一键下载并提取。人物包平铺成
`<资源库>/<人物ID>/{立绘 png, 缩略图 png, <11位剧情ID>/…}`，JSON 引用同步改写成同级裸文件名，
不留播放器专用空壳层级、不留 `.bin`、不留 Unity 原始目录镜像。

更新 Catalog 后，筛选卡右侧的「查看本次新增」可直接切到本次新增的那批 Bundle，按人物 ID 筛一遍
就能看出新角色。

## 说明

- 下载站按 TLS ClientHello 指纹拦截普通 Python 请求，`core/net_fetch.py` 内置浏览器指纹协商
  （safari / firefox 优先），无需额外配置；代理留空则自动读系统代理。
- Live2D 贴图的纯红抠图背景按 `R≥250 且 G≤48 且 B≤25` 判透明，覆盖 FF0000 / FF0018 / FF2D00
  这一族关键色，同时不吃 255,86,41 这类正常红橙美术色；阈值在设置页可调。
- 动作数据没有独立 motion 文件，按 `.anim` 内的参数做数学计算还原，与原始动作略有出入；映射关系
  由逆向 moc3 正则筛选得出。

详细步骤见 `README_使用说明.txt`，资源表口径见 `README_资源表与Catalog设置.txt`。
