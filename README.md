# 油墨研磨配色台（inkgrind）

**所属领域**：应用开发 · 全栈  
**端口**：13511  

研磨批次以看板四列流转：研磨中 → 待色样比对 → 已锁定配方 → 可调度。主界面为 Kanban 卡片 + 右侧详情抽屉（非侧栏向导、非 MES 大表）。

## 技术栈

- 后端：FastAPI，扁平模块 `lot_board.py`、`kettle_ops.py`、`color_lab.py`、`viscosity_desk.py`、`dispatch_desk.py`、`wash_gate.py`、`auth_session.py`、`sqlite_boot.py`
- 前端：Vue 3（CDN）+ 暖色油墨主题
- 数据：SQLite 文件库 + `fixtures/seed_board.json`

## 登录

- 账号：`mixer01`
- 密码：`mixer01`

## 本地开发

```bash
cd projects/33-inkgrind
pip install -r requirements.txt
uvicorn backend.main:app --reload --port 13511
```

浏览器打开 http://127.0.0.1:13511 （Docker Compose 映射到宿主 13724）

## 测试

```bash
pytest -q
```

## inkgrind-14 · 投料湿重与溶剂减重须同笔对齐

主链路：一号釜「分散釜甲」(kettle_no=1) 上「琥珀金」IG-2401-A (lot_id=1)
的湿重增加与溶剂减重扣减必须同笔对齐；少一克或溶剂缺失都不得单独过账。

- 甲路径（严格事务）：`POST /api/kettles/{no}/feed` 带 `"mode":"jia"` 与同一
  `pen_key`；差额 `wet_weight_g - solvent_reduction_g != 0` 时返回 422，
  `pen_records` / `pen_ledger_entries`（wet、solvent 两条）/
  `feed_registrations` 一个事务内同成同败。
- 乙路径（影子对账袋）：`POST /api/pen/shadow` 先把未对齐整对写入
  `shadow_pen_bag`（正式三账不增）；`POST /api/pen/shadow/{pen_key}/promote`
  补齐至差额 0 后单事务原子升正。
- 统一读模型 `GET /api/pen/lot/{lot_id}/alignment` 供研磨看板抽屉、
  调度队列（`/api/dispatch/queue` 过滤 `gap` 批次并回传 `blocked_unaligned`）、
  色样实验室（`/api/lab/swatch` 拒绝未对齐缸）共用；粘度台读数与该口径
  完全隔离，粘度达标不能当作溶剂已扣。
- 争用安全：进程级写锁 + `pen_key` UNIQUE + `UNIQUE(pen_id, leg)`，
  并发同笔改写至多一条正式笔头。

先红后绿的三个指定测试：

```bash
pytest tests/ig_f14_same_pen_jia.py tests/ig_f14_solvent_gap_yi.py tests/ig_f14_pen_race.py -v
```

并发双请求脚本（纯标准库，先启动服务再运行；默认打 http://127.0.0.1:13511，
可用 `--base-url` 或 `INKGRIND_BASE` 覆盖；第二账号 mixer02/mixer02 已入种子）：

```bash
python3 race_ig_f14_pen_duel.py
```

## 容器

```bash
docker compose up -d --build
```

服务监听 http://localhost:13511

## 裁切口

见 [CUTS.md](./CUTS.md)。