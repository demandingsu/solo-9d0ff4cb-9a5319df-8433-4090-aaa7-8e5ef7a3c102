# 集卡换卡退回系统（FastAPI + SQLite + Docker Compose）

一张卡可能已经连换好几手；当有人要退某一笔换卡时，系统凭**原单号**生成退回清单，
把两张卡“在该单之后办成且尚未退”的换卡单全部牵连进来，按**从新到旧、能实际还卡**
的顺序写清“谁把哪张卡还给谁”。清单开出后换卡照常登记；确认时若范围已变，会返回
一份新清单且本次不入账；若只有无关新换卡，则照常确认。确认在一个事务内更新整份
清单涉及的全部持卡人，重复确认只退一次。

## 一、快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build
```

启动后：

- Swagger 交互文档（演示入口）：<http://localhost:8000/docs>
- OpenAPI：<http://localhost:8000/openapi.json>
- 健康检查：<http://localhost:8000/health>

SQLite 数据保存在命名卷 `card-return-data`（容器内 `/data/cards.db`），容器重建不丢。
清理演示数据：`docker compose down -v`。

想在 `/docs` 里直接看到“多手退回”的样例数据，可在另一个终端执行：

```bash
docker compose exec card-return python scripts/seed_demo.py
```

> 注意：镜像只打包 `app/`；`scripts/seed_demo.py` 在宿主机运行即可（它只走 HTTP）：
> `python3 scripts/seed_demo.py`（需要本机有 Python 标准库，无需安装依赖）。
> 脚本会造好 `DEMO-E1/E2/E3` 三手链并开出退回清单，然后在 `/docs` 中对该清单点
> `POST /return-lists/{list_no}/confirm` 即可演示确认与重复确认。

## 二、本地裸跑（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或 make run（带 --reload）
```

数据库路径由环境变量 `DB_PATH` 控制，默认 `./data/cards.db`。

## 三、端到端实测

```bash
# 方式 1：脚本自动拉起 uvicorn + 临时 SQLite，跑完即弃（仅需 fastapi/uvicorn 已安装）
python3 tests/e2e_check.py

# 方式 2： against 已启动的服务（Docker Compose 起来后）
BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_check.py

# 或：make test / make test-against-compose
```

脚本共 93 项断言，覆盖：多手退回、确认前再换卡导致范围扩大出新清单且不入账、
无关换卡不影响确认、重复确认幂等、核对失败/重复约束、6 单分支交织链的还卡顺序、
`/docs` 可达。实测结果见 [`实测报告.md`](./实测报告.md)。

## 四、API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/cards` | 登记卡号 `card_no` 与初始持有人 `initial_holder` |
| GET | `/cards` | 列出卡（可 `?holder=姓名` 过滤） |
| GET | `/cards/{card_no}` | 卡当前持有人 + 全部换卡历史 |
| POST | `/exchanges` | 登记换卡单 `{order_no?, party_a, card_a, party_b, card_b}`；按双方**现持**卡号核对，通过才入账并交换持有人 |
| GET | `/exchanges` | 换卡单列表（可 `?status=posted|refunded`） |
| GET | `/exchanges/{order_no}` | 查单笔换卡单 |
| POST | `/return-lists` | `{original_order_no}` 凭原单开退回清单（闭包 + 逆序还卡步骤） |
| GET | `/return-lists` | 清单摘要列表 |
| GET | `/return-lists/{list_no}` | 清单完整内容：批次（原单/受牵连）与逐步还卡指令 |
| POST | `/return-lists/{list_no}/confirm` | 确认：范围变 → 返回新清单、`scope_changed=true`、不入账；未变 → 事务内原子退回；已确认 → 幂等回放 |

错误响应统一为：

```json
{"ok": false, "error": {"message": "中文原因", "details": { ... }}}
```

常见状态码：`400` 参数/同人同卡/未登记卡；`404` 单号或卡号不存在；
`409` 现持核对不符、卡号/单号重复、原单已退、确认已被取代的旧清单。

## 五、业务算法（与需求逐条对应）

1. **登记与核对入账**：`cards` 表保存卡号、初始持有人、当前持有人。
   `POST /exchanges` 在 `BEGIN IMMEDIATE` 写事务内校验
   `cards.current_holder[card_a] == party_a` 且 `...[card_b] == party_b`，
   任一不符返回 `409 holder_mismatches`（含申报值与实际持有人），不写任何数据；
   通过后插入 `exchanges`（全局单调 `seq`）并在同一事务交换两张卡的持有人。
2. **退回闭包**：从原单出发 BFS；对闭包内每一笔单的两张卡，拉入所有
   `seq` 更晚、`status='posted'` 的涉卡换卡单，递归至不动点。
   已 `refunded` 的单不重复拉入（其效果已由早先确认回滚）。
3. **还卡顺序**：闭包内订单按 `seq` 降序（最新办成的先退），每笔生成两条反向指令
   （`party_b 把 card_a 还给 party_a`、`party_a 把 card_b 还给 party_b`）。
   开清单时用一份持有人推演逐步骤校验“还卡人此刻确持该卡”，从数学上保证顺序可执行；
   确认执行时在事务内再核对一次。
4. **清单快照与范围比对**：清单、批次项、步骤、开单时的持有人推演全部落库；
   `scope_key` 为闭包单号按序号升序的指纹。确认时在同一写事务内重算闭包：
   - 指纹不同 → 生成新 `draft` 清单（`derived_from` 指向旧单），旧单置 `superseded`
     并记 `superseded_by`，提交返回 `scope_changed=true` 的新清单；**不更新任何持卡人**。
   - 指纹相同 → 逐步核对并更新全部涉卡持卡人、把闭包内换卡单置 `refunded`
     并写 `refund_list_no`、清单置 `confirmed`，一次提交。
5. **无关新换卡**：若新单两张卡都不在闭包可达范围，重算闭包指纹不变，确认照常；
   该新单早已入账，确认退回不会触碰它。
6. **幂等**：对 `confirmed` 清单再次 confirm，只累加 `confirm_count` 并回放原清单，
   不执行任何更新；并发双确认由 SQLite 写锁 + 状态/现持校验保证恰好一次。

## 六、目录结构

```
app/
  main.py      # FastAPI 路由与应用装配
  db.py        # SQLite 连接、WAL、建表 schema
  schemas.py   # Pydantic 请求模型与清洗
  domain.py    # 核对入账、闭包、还卡计划、确认/幂等等全部业务逻辑
tests/
  e2e_check.py # 93 项端到端断言（可自启服务或指向 BASE_URL）
scripts/
  seed_demo.py # 给 /docs 手工演示灌三手链样例
Dockerfile
docker-compose.yml
requirements.txt
Makefile
实测报告.md
```
