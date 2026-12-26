# COTW ESP

《猎人：荒野的召唤》单人模式只读提示工具，当前版本 2.1。

程序只读取游戏内存，不修改游戏文件，不向游戏进程注入代码。

## 预览

![程序界面](docs/preview-ui.png)

| 游戏内预览 | 游戏内预览 |
| :---: | :---: |
| ![预览 1](docs/1.png) | ![预览 2](docs/2.png) |
| ![预览 3](docs/3.png) | ![预览 4](docs/4.png) |

## 使用说明

- 发布版保持 `COTW-ESP 2.1 动物实时位置显示.exe` 与 `ESP_data` 同级，直接运行 EXE。
- 先进入游戏单人保护区，程序会自动连接；校准后会自动读取体重评分和毛皮数据。
- `F8` 切换显示，`F9` 退出。
- 源码运行需要 Windows、Python 3.10+ 和 Pillow：

```bat
python -m pip install -r requirements.txt
python main.py
```

也可以双击 `run.bat`。

## 项目说明

- 程序显示动物和鸟类的标签、定位框、狩猎等级、名称、性别、距离、血量、毛皮和百分比。
- 毛皮数据、体重评分数据由游戏归档和 RTPC 提取；校准负责更新偏移和名称表。
- 数据文件位于 `ESP_data`；运行时文件说明见下方。
- `main.py` 为界面和线程入口，`cotw/` 为核心逻辑，`tests/` 为测试，`tools/` 为数据提取工具，`docs/` 为预览图。

## 更新说明

### 2.1

- 版本区显示当前游戏版本、ESP 匹配版本、名称表及两份数据状态，三行排列。
- 删除旧内置物种目录，物种名称、狩猎等级和奖杯等级改用当前读取的数据。
- 校准后自动读取体重评分和毛皮数据；数据状态记录最近一次读取结果。
- 增加毛皮稀有度显示、评分百分比显示和五种定位框样式。

## 构建与测试

```bat
python -m pip install -r requirements-dev.txt
pyinstaller --noconfirm --clean "COTW ESP.spec"
python -m unittest discover -s tests
```

构建产物位于 `dist` 目录。

## 运行时文件

`ESP_data` 下的 `config.json`、`calibration.json`、`name_table.tsv`、`fur_variants.tsv`、`scoring_ranges.tsv`、`data_status.json` 和 `unknown_species.log` 为运行时文件；`unknown_species.log` 仅在遇到无法匹配的物种时生成，可以删除。

## 许可与数据来源

- 本项目采用 MIT License，详见 [LICENSE](LICENSE)；第三方声明详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 游戏内数据：物种名称、体重评分和毛皮数据来自当前游戏目录的 `theHunterCotW_F.exe`、`archives_win64` 归档及 `global/global_animal_types.blo` RTPC 的解析结果。
- 游戏归档目录、ADF `StringLookup` 解析参考了 deca 项目：https://github.com/kk49/deca （MIT License）。
- 哈希计算使用 Bob Jenkins 的 lookup3（hashlittle2），属于公有领域实现。
- 实现思路与部分内容参考了小黑盒帖子，作者：@河边兔子。

## 重要声明

> 本项目仅限在《猎人：荒野的召唤》单人模式下使用，仅供学习、交流和分享游戏心得。严禁用于在线多人模式、商业销售、付费代练、破坏他人游戏体验、损害他人合法权益或任何违反法律法规及游戏服务条款的途径。
>
> 本项目与游戏开发商、发行商及平台无关联。如相关权利人认为本项目内容侵犯其合法权益，请及时通过本仓库 Issues 联系作者；作者将在核实后删除或调整相关内容。

## 免责声明

1. 本项目及源代码按“现状”提供，作者不对其完整性、准确性、可用性、及时性作任何明示或默示保证。
2. 使用者应自行确认下载、安装、使用、分发本项目的行为符合所在地区的法律法规、平台规则及游戏服务条款。因使用本项目产生的直接或间接损失、账号处罚、设备故障、数据丢失、第三方索赔或法律纠纷，由使用者自行承担；在适用法律允许的范围内，作者不承担由此产生的责任。
3. 本项目仅限于单人模式下的学习与游戏心得交流，禁止用于在线多人模式、商业销售、付费代练、恶意干扰、欺诈或其他破坏游戏公平性、损害他人合法权益的用途。
4. 本项目与游戏开发商、发行商及平台无关联，相关商标、名称、游戏内容及素材的权利归各自权利人所有。
5. 如相关权利人认为本项目内容侵犯其合法权益，请及时联系作者并提供具体内容及权属信息；作者将在核实后删除或修改相关内容。
