# 集卡换卡退回 + 代管袋领袋拆袋系统（FastAPI + SQLite + Docker Compose）

一张卡可能已经连换好几手；当有人要退某一笔换卡时，系统凭**原单号**生成退回清单，
把两张卡“在该单之后办成且尚未退”的换卡单全部牵连进来，按**从新到旧、能实际还卡**
的顺序写清“谁把哪张卡还给谁”。清单开出后换卡照常登记；确认时若范围已变，会返回
一份新清单且本次不入账；若只有无关新换卡，则照常确认。确认在一个事务内更新整份
清单涉及的全部持卡人，重复确认只退一次。

在换卡退回账之外，本系统新增**柜台代管袋**业务：会务员凭“会员 + 袋里卡号”
封袋，逐卡核对“卡归这位会员、且没装在柜台其他袋里”，全部通过即发**领袋单**；
会员到柜台凭单号**一次领走整袋**。开单后换卡、退回照常入账，而袋内卡只要在
领袋前随一次入账换了持有人，领袋单即刻**作废且不可恢复**（后来换回也不能领）；
待拆袋查询会列出转过手的卡与现持有人；作废袋须经柜台**确认拆袋**后，卡才能
重新装袋。领取与换卡/退回并发时由 SQLite 写锁保证“先办成的为准”；只有首次
领取放行，再扫原单只回原领取回执。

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

想在 `/docs` 里直接看到样例数据，可在另一个终端执行（脚本只走 HTTP，宿主机
Python 标准库即可，无需进容器）：

```bash
# 换卡退回多手链 + 退回清单样例
python3 scripts/seed_demo.py

# 代管袋：顺利领袋 / 换卡作废待拆 / 换回也不能领 三组样例 + 打印 /docs 操作指南
python3 scripts/seed_bag_demo.py
```

> 注意：镜像只打包 `app/`；`scripts/` 下脚本在宿主机运行即可（它们只走 HTTP）：
> `python3 scripts/seed_demo.py`、`python3 scripts/seed_bag_demo.py`
> （需要本机有 Python 3，脚本仅用标准库）。
> `seed_demo.py` 会造好 `DEMO-E1/E2/E3` 三手链并开出退回清单，然后在 `/docs`
> 中对该清单点 `POST /return-lists/{list_no}/confirm` 即可演示确认与重复确认。
> `seed_bag_demo.py` 会造好三组代管袋样例并打印每组的 `/docs` 调用体与 curl，
> 按其“下一步演示”1–8 步即可在 `/docs` 亲手演示封袋、领袋、回执回放、作废
> 拒绝、待拆查询、确认拆袋与重新装袋、整袋退回核对。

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

脚本共 212 项断言，覆盖：多手退回、确认前再换卡导致范围扩大出新清单且不入账、
无关换卡不影响确认、重复确认幂等、核对失败/重复约束、6 单分支交织链的还卡顺序、
`/docs` 可达；以及代管袋全流程（封袋两核对与整袋退回、发领袋单、首次领取回执、
重复扫码回放原回执、换卡/退回联动作废、换回不复活、待拆袋转手卡与现持有人、
确认拆袋后重装、各兼容性别名）和领取↔换卡 8 轮并发竞速 + 并发双扫唯一首次放行。
实测结果见 [`实测报告.md`](./实测报告.md)。

## 四、API 一览

换卡退回域：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/cards` | 登记卡号 `card_no` 与初始持有人 `initial_holder` |
| GET | `/cards` | 列出卡（可 `?holder=姓名` 过滤）；卡详情另含 `bag_membership` 当前袋占用 |
| GET | `/cards/{card_no}` | 卡当前持有人 + 全部换卡历史 + 当前所在柜台袋（如有） |
| POST | `/exchanges` | 登记换卡单 `{order_no?, party_a, card_a, party_b, card_b}`；按双方**现持**卡号核对，通过才入账并交换持有人；若涉袋卡则同事务联动作废领袋单 |
| GET | `/exchanges` | 换卡单列表（可 `?status=posted|refunded`） |
| GET | `/exchanges/{order_no}` | 查单笔换卡单 |
| POST | `/return-lists` | `{original_order_no}` 凭原单开退回清单（闭包 + 逆序还卡步骤） |
| GET | `/return-lists` | 清单摘要列表 |
| GET | `/return-lists/{list_no}` | 清单完整内容：批次（原单/受牵连）与逐步还卡指令 |
| POST | `/return-lists/{list_no}/confirm` | 确认：范围变 → 返回新清单、`scope_changed=true`、不入账；未变 → 事务内原子退回（涉袋卡同事务作废袋单）；已确认 → 幂等回放 |

代管袋 / 领袋域（标签：`代管袋·封袋与拆袋`、`领袋单·柜台领取`）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/bags/seal` | **会务员封袋** `{member, card_nos[], operator?}`（卡号清单也接受别名 `cards`）：逐卡核对已登记、`current_holder==member`、不在 `sealed/void` 其他袋；任一不符 → 409 `seal_rejected` + 全部 `rejections`（`card_not_registered/holder_mismatch/in_other_bag`），**整袋退回不建单**；通过 → 201 返回袋详情与 `pickup_order`（领袋单 `PK-...`） |
| GET | `/bags` | 袋列表摘要（可 `?status=sealed\|void\|picked_up\|unsealed&member=`），含卡数与转手卡数 |
| GET | `/bags/pending-unseal` | **待拆袋**（`void`）清单：每袋列出 `turned_cards`——转过手的卡、封袋持有人、**现持有人**、是否换回与完整转手链；短别名 `/bags/pending` |
| GET | `/bags/{bag_no}` | 袋详情：状态、领袋单、袋内卡快照/现持有人/转手记录、全部事件流水 |
| POST | `/bags/{bag_no}/unseal` | **柜台确认拆袋** `{operator?}`（别名 `/bags/{bag_no}/open`）：仅 `void` 袋可拆；→ `unsealed` 后卡解除占用可重装；重复调用幂等回放；对非作废袋 409 |
| POST | `/pickups/claim` | **会员凭单号领袋** `{order_no? 或 pickup_no}`（也可填袋号）：首次 → 200 `first_pickup=true` + 领取回执 `RC-...`；已领 → 200 `replayed=true` 回放**同一回执**；已作废 → 409 `status=voided` 附转手卡；单号不存在 → 404 |
| POST | `/pickups/{pickup_no}/claim` | 路径式领袋，语义同上；另有袋号路径别名 `POST /bags/{bag_no}/claim` |
| GET | `/pickups` | 全部领袋单及袋状态 |
| GET | `/pickups/{pickup_no}` | 领袋单 + 对应袋详情（单号或袋号均可） |

> 路径命名以本表为准（全部带中文 summary，直接在 `/docs` 按标签
> “代管袋·封袋与拆袋 / 领袋单·柜台领取”浏览；OpenAPI 共 22 个路径键）。
> 为兼容不同调用习惯，另提供同一处理函数的别名：封袋也可 `POST /bags`（与
> `/bags/seal` 同体，卡号字段也接受 `cards`）；待拆清单也可 `GET /bags/pending`；
> 拆袋也可 `POST /bags/{bag_no}/open`；领袋也可
> `POST /bags/{bag_no}/claim`、`POST /bags/{bag_no}/pickup` 或
> `POST /pickups/{pickup_no}`（与 `POST /pickups/{pickup_no}/claim` 同语义，
> 单号填领袋单号或袋号均可）。

错误响应统一为：

```json
{"ok": false, "error": {"message": "中文原因", "details": { ... }}}
```

常见状态码：`400` 参数/同人同卡/未登记卡/空单号/非法袋状态；`404` 单号或卡号/袋不存在；
`409` 现持核对不符、卡号/单号重复、原单已退、确认已被取代的旧清单、**封袋整袋退回
（`seal_rejected` + `rejections`）、领取作废单、对非作废袋拆袋**；`422` 请求体字段
非法（如 `card_nos` 重复或为空）。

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

### 代管袋 / 领袋（本次新增，与上面的换卡退回账共用 cards 持有人账）

7. **封袋两核对、一张不符整袋退回**：`POST /bags/seal` 在 `BEGIN IMMEDIATE`
   事务内对每张卡依次核对：已登记；`cards.current_holder == member`；不存在
   `status IN ('sealed','void')` 的袋经 `bag_cards` 占用该卡（即“没装在柜台的
   其他袋里”）。全部通过才同事务写 `bags`(sealed)、`bag_cards`（含
   `holder_at_seal` 快照）、`pickup_orders`(active) 与 sealed 事件，发出
   `PK-...` 领袋单；任一不符抛 409，`details.rejections` 一次性列全所有卡的
   原因（`card_not_registered` / `holder_mismatch` 带 `actual_holder` /
   `in_other_bag` 带原袋号与领袋单号），事务回滚，**不建袋、不发单**。
8. **入账联动作废（换卡与退回都算“一次入账”）**：`register_exchange` 在两张卡
   持有人 UPDATE 之后、`confirm_return_list` 在整份清单步骤更新之后，都在**同一
   事务**内调用 `bag_domain.record_holder_changes`。对每个实际发生持有人变动的
   卡，若它在某个 sealed/void 柜台袋中：写一条 `turnover` 事件（前后持有人、
   `ref_type=exchange|return_list`、单号、换卡 `seq`）；若袋仍 sealed、单仍
   active，则同事务把袋置 `void`、单置 `voided`（记 `void_reason/void_ref_*`）
   并写 `voided` 事件。作废是**单向不可逆**状态：之后再有换卡把卡换回，只追加
   转手流水，不会复活领袋单。
9. **待拆袋查询**：`GET /bags/pending-unseal` 返回所有 `void` 袋；每袋的
   `turned_cards` 取有 turnover 流水或现持有人≠封袋快照的卡，给出
   `holder_at_seal / current_holder / swapped_back / turnovers[]`，即需求要求的
   “列出转过手的卡和它们的现持有人”。
10. **确认拆袋与重新装袋**：`POST /bags/{bag_no}/unseal` 仅接受 `void` 袋，
    置 `unsealed`、记操作人与事件；seal 的占用查询只认 sealed/void，故拆袋后
    袋内卡立即可以装入新袋。重复拆袋幂等回放；对 sealed/picked_up/unsealed
    之外的状态调用返回 409。
11. **领取：首次唯一放行 + 原回执回放**：`POST /pickups/claim`（或
    `/pickups/{pickup_no}/claim`，单号与袋号均可）整个判定在
    `BEGIN IMMEDIATE` 内重读状态：`picked/picked_up` → 用落库回执号与领取时间
    组装**原回执**返回 `replayed=true, first_pickup=false`；`voided/void` →
    409 并附作废来源与转手卡；`active/sealed` → 事务内逐卡终检现持有人仍为
    会员，通过才生成 `RC-...` 回执、单置 picked、袋置 picked_up、写 picked
    事件并一次提交（领取本身**不改变持卡人**——卡本就归会员，交付的是实物袋）。
    终检发现不符的兜底路径会当场作废并提交后返回 409。
12. **并发先办成的为准**：领取与换卡/退回的写事务都先取 SQLite 写锁
    （`busy_timeout=15s` + WAL），而“持有人变动 + 袋作废”在入账事务内原子
    提交。入账先提交 → 领取事务读到 voided 被拒；领取先提交 → 袋已
    picked_up，随后入账照常完成，钩子只认 sealed/void 袋、不会误伤已领走的袋。
    同一领袋单并发双扫由状态更新 + 写锁保证恰好一次 `first_pickup`，另一次
    回放同一回执（`tests/e2e_check.py` 场景 G 的 8 轮竞速与双扫探针实测）。

## 六、目录结构

```
app/
  main.py        # FastAPI 路由与应用装配（换卡退回 + 代管袋全部端点）
  db.py          # SQLite 连接、WAL、建表 schema（含 bags/bag_cards/pickup_orders/bag_events）
  schemas.py     # Pydantic 请求模型与清洗
  domain.py      # 登记/核对入账、退回闭包、还卡计划、确认幂等；入账事务内调用袋钩子
  bag_domain.py  # 封袋核对、领袋状态机、作废钩子、待拆查询、领取回执、确认拆袋
tests/
  e2e_check.py   # 212 项端到端断言（可自启服务或指向 BASE_URL；含并发竞速探针）
scripts/
  seed_demo.py      # 给 /docs 手工演示灌三手链退回样例
  seed_bag_demo.py  # 给 /docs 演示领袋/作废待拆/拆袋重装的三组代管袋样例与操作指南
Dockerfile
docker-compose.yml
requirements.txt
Makefile
实测报告.md
```
