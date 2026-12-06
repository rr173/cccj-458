# 青少年工艺联展图录刊发后端

用 Python 标准库 + SQLite 实现的 HTTP 服务，支持按参观团分批刊发/更新图录、作者署名授权、团间知识隔离、匿名性检查、请求幂等、下架后事实保留、重启续办以及并发操作的完整顺序；并支持实体作品巡展物流：场馆办理身份、纸单交接乱序补报、保管路径推理、争议裁决与外运放行凭据管理；还支持联展按场次入场：线上整团预约、入场台分批授权、断网散客放行与恢复联网后的乱序流水补传裁决；巡展撤场时另设**受潮隔离域**：确定受潮/衬垫转用（时间范围不确定且可订正收窄）/干燥完成三类记录、保守的“存在一种可行时刻安排即隔离”判定、可核查的受潮链举证，以及隔离与外运放行凭据的即时联动。

## 1. 快速启动

环境要求：Python 3.11+（只使用标准库，不需要 `pip install`）。

```bash
cd /workspace

# 初始化数据库（也可直接启动，服务会自动建表）
python3 -I catalog_service.py init-db --db data/catalog.db

# 启动 HTTP 服务
python3 -I catalog_service.py serve \
  --db data/catalog.db \
  --host 127.0.0.1 \
  --port 8080
```

健康检查：

```bash
curl -s http://127.0.0.1:8080/health
```

本地演示数据库会内置一个馆员令牌：

```text
Authorization: Bearer dev-librarian-token
```

如需更换，可在首次初始化前设置 `CATALOG_LIBRARIAN_TOKEN`。作者令牌和参观团令牌通过馆员接口签发；生产部署时应把这套简单令牌替换为正式身份认证和 HTTPS。

## 2. 一键复跑示例

另开一个终端：

```bash
cd /workspace
./examples/demo.sh
# 或：python3 -I examples/demo.py
```

演示脚本会：

1. 在临时目录创建全新 SQLite 数据库并启动服务子进程；
2. 登记 4 位作者、4 件作品和真实对应关系，然后开馆锁定；
3. 创建“第一团（见过带标签旧刊）”和“第二团（只见过无标签编号）”；
4. 用同一署名意图演示第一团整批拒绝、第二团通过；
5. 重放成功请求、用同一请求编号改内容；
6. 验证团令牌不能访问馆员对应表、不能跨团读取刊次；
7. 下架第一团旧刊后再次刊发，证明旧标签仍参与判断；
8. 重启服务子进程，再做幂等重放和历史查询；
9. 演示作者撤回后新署名被拒、旧署名仍可见；
10. 运行撤回/刊发并发竞争和两次刊发并发竞争，并校验每个结果对应的事件顺序。

最近一次完整运行包含 90 项以上断言，全部通过；并发轮次中自然观测到了“刊发先提交”和“撤回先提交”两种串行顺序。

巡展物流乱序补报演示（含“待用凭据因迟到单据失效”的完整复跑）：

```bash
./examples/logistics_demo.sh
# 或：python3 -I examples/logistics_demo.py
```

该脚本演示：场馆登记与办理令牌、接收方先收录/发出方后补报、同编号原样补报返回原凭据与改内容重报拒绝、迟到合格单据触发路径变化与争议、一张待用外运放行凭据为何立即失效且裁决恢复原路径后也不复活、争议裁决与未选中分支保留、凭据只准保管场馆核销一次、场馆视角隔离、两种并发串行顺序以及重启续办。

巡展撤场受潮隔离演示（一条时间不确定的两跳衬垫链如何阻止外运，订正收窄后如何重新放行）：

```bash
./examples/moisture_demo.sh
# 或：python3 -I examples/moisture_demo.py
```

该脚本在临时目录启动全新服务，用真实 UTC 分钟时间轴走通：三件已登记巡展作品先拿到待用放行凭据 → 录入确定受潮时刻 → 录入两条时间范围不确定的衬垫转用（同一块衬垫在作品间重复使用）→ 保守判定给出两跳受潮链并隔离三件作品、两张待用凭据立即以 `MOISTURE_QUARANTINE` 失效 → 隔离作品不能新领/核销凭据、保管归属不变、场馆仍可查办本站凭据 → 编号原样重放与同号改内容拒绝 → 用新证据把第一跳范围收窄到受潮确认之前（原始范围与订正历史均保留），链不成立、作品解除隔离 → 补录干燥完成记录解除起因作品 → 按现有规则重新签发并核销全部凭据、旧失效凭据不复活 → 重启后记录、订正历史与结论全部续办。脚本包含 50 项断言。

入场域乱序补传演示（先收到交回单释放名额、名额被参观团预约，再补齐较早入场明细）：

```bash
./examples/admission_demo.sh
# 或：python3 -I examples/admission_demo.py
```

自动化测试：

```bash
python3 -I -m unittest discover -s tests -v
```

## 3. 核心演示场景

公开名册与真实对应关系（馆员可见，团不可见）：

| 作者 | 标签 | 真实作品 |
|---|---|---|
| 林一 `a-lin` | 年级=初一，工坊=陶艺 | `w-lin` |
| 陈二 `a-chen` | 年级=初一，工坊=木工 | `w-chen` |
| 王三 `a-wang` | 年级=初二，工坊=陶艺 | `w-wang` |
| 赵四 `a-zhao` | 年级=初二，工坊=木工 | `w-zhao` |

### 一次署名怎样意外指明另一件作品

第一团此前的刊次 `demo-g1-prior-001` 已公开展示：

```json
{
  "work_id": "w-chen",
  "public_number": "G1-02",
  "tags": [{"category": "年级", "value": "初一"}],
  "named": false
}
```

本次拟刊发的新批只指定：

```json
{
  "request_id": "demo-g1-name-lin-001",
  "entries": [
    {
      "work_id": "w-lin",
      "public_number": "G1-01",
      "tags": [],
      "named": true
    }
  ]
}
```

团员已知：

- `G1-01` 的作者是林一；
- `G1-02` 的作者具有“初一”标签；
- 名册中“初一”只有林一和陈二；
- 每位作者恰好一件作品。

林一已经对应 `G1-01`，所以 `G1-02` 只能对应陈二。`G1-02` 是已展示但从未在该团署名的作品，其可能作者数为 1，因此整批拒绝：

```json
{
  "status": "rejected",
  "reason": "PRIVACY_CHECK_FAILED",
  "failed_work_numbers": ["G1-02"],
  "failed_works": [
    {
      "work_number": "G1-02",
      "possible_author_count": 1,
      "possible_author_ids": ["a-chen"],
      "possible_author_names": ["陈二"]
    }
  ]
}
```

即使馆员随后下架包含 `G1-02` 标签的旧刊，后端汇总的仍是所有已提交刊次，因此用新请求编号再次刊发同样会被 `G1-02` 阻断。

### 同一个署名请求为何在较少图录的团可以通过

第二团此前只见过 `G2-02` 的编号，没有见过“初一”标签。同一署名请求把 `G2-01` 实名给林一后：

- `G2-01` 已署名，不参与匿名性检查；
- `G2-02` 没有任何标签约束；
- 排除已被 `G2-01` 占用的林一后，`G2-02` 仍可能是陈二、王三或赵四，共 3 位作者。

因此该批返回 `201 accepted`。两个团的已知事实分别按 `group_id` 累积，互不影响。

## 4. HTTP API

所有管理接口使用：

```http
Authorization: Bearer <token>
Content-Type: application/json
```

### 馆员：初始化与开馆

- `POST /api/admin/exhibition/setup`
  - 登记 `title`、`authors[]`（`author_id`、`name`、`tags[]`）和 `works[]`（`work_id`、`author_id`、`title`）。
  - 校验每位作者恰好一件作品、标签结构合法。
  - 开馆后拒绝修改。
- `POST /api/admin/exhibition/open`：开馆并固定名册、标签和对应关系。
- `GET /api/admin/exhibition` 或 `GET /api/admin/mapping`：馆员查看完整名册和真实映射。

### 馆员：参观团、令牌和刊发

- `POST /api/admin/groups`：创建参观团，响应中一次性返回该团令牌。
- `POST /api/admin/tokens`：签发 `librarian`、`author` 或 `group` 令牌。
- `POST /api/admin/groups/{group_id}/preview`：不落库推演，返回与正式刊发相同的候选作者和是否会通过。
- `POST /api/admin/groups/{group_id}/issues`：正式刊发。
  - 请求体必须包含 `request_id`，也可用 `X-Request-ID` 或 `Idempotency-Key` 头。
  - `entries[]` 包含：
    - `work_id`：馆员登记的内部作品 ID；
    - `public_number`：该团内稳定的公开编号；
    - `tags[]`：`{category, value}` 或字符串；必须属于该作品真实作者；
    - `named`：是否实名展示；为 `true` 时检查作者对该团的当前授权。
  - 成功：`201`，返回 `issue_id`、团内 `issue_number`、全局 `order_seq`。
  - 隐私或授权不通过：`422`，整批不产生刊次，返回 `failed_work_numbers`。
  - 同一 `request_id` 原样重放：返回首次结果并带 `X-Idempotent-Replay: true`。
  - 同一 `request_id` 搭配不同规范化内容：`409 REQUEST_ID_REUSED`。
- `POST /api/admin/groups/{group_id}/issues/{issue_id}/visibility`
  - body：`{"available": false}` 停止向团员提供刊次；`true` 恢复。
- `POST /api/admin/groups/{group_id}/issues/{issue_id}/hide`：等价于下架。
- `GET /api/admin/events?group_id=&limit=`：查询全局/团内事件顺序。
- `GET /api/admin/publication-requests/{request_id}`：查询幂等请求记录。

### 作者：只管理自己的授权

使用作者令牌：

- `GET /api/authors/me`：查看本人标签和各团授权状态。
- `PUT /api/authors/me/authorizations`
  - body：`{"group_id": "g1", "active": true}` 或 `false`。
- `POST /api/authors/me/authorizations/{group_id}/grant`
- `POST /api/authors/me/authorizations/{group_id}/revoke`

撤回后，新的含该作者实名的刊次会被整批拒绝；历史刊次中的署名和标签仍保留在该团知识中。

### 参观团：只能访问本团公开内容

使用团令牌，团身份由令牌决定，请求路径中不需要也不能指定其他团：

- `GET /api/groups/me/roster`：公开作者名册和标签。
- `GET /api/groups/me/issues`：当前可提供的刊次列表。
- `GET /api/groups/me/issues/{issue_id}`：读取单个未下架刊次。

团令牌访问 `/api/admin/mapping` 返回 `403`；访问其他团的刊次返回 `404`。

## 5. 隐私检查的精确含义

后端为每个团维护：

```text
Known(group) = 该团所有已提交 issue_entries 中的标签 ∪ 署名
             + 本次拟刊 entries
             + 公开名册
             + “每位作者恰好一件作品”
```

对每件已展示作品 `w`，先根据标签得到允许作者集合：

- 若已有署名事实，则允许集合只有该署名作者；
- 否则允许集合为所有拥有该作品全部已展示标签的名册作者。

然后构造“已知作品 → 作者”的二分图，并用增广匹配判断是否存在覆盖全部已知作品的一对一分配。未在该团出现的作品由剩余作者承接；因为作者数等于作品数，任何覆盖已知作品的部分匹配都能扩展成完整一一对应。

对每件从未署名的作品 `w` 和每个候选作者 `a`，强制 `w -> a` 后检查其余作品是否仍能匹配。若可行，则 `a` 属于该作品在所有相符分配中的可能作者集合。最终要求：

```text
possible_author_count(w) >= 2
```

任一旧作品或本次新作品不满足，或事实本身无法匹配，则整批拒绝。拒绝响应中的 `failed_work_numbers` 使用该团稳定公开编号，方便馆员定位。

## 6. 并发、幂等和重启

- 每次刊发使用唯一 `request_id`，并对规范化请求计算 SHA-256。
- `publication_requests` 保存首次状态、HTTP 状态和完整响应；成功重放直接返回原结果。
- 所有刊发、授权变更、下架都在 SQLite `BEGIN IMMEDIATE` 写事务中执行。SQLite 写锁使这些事务串行提交；`events.seq` 是全局单调顺序。
- 刊发事务在持锁后重新读取授权和全部历史事实，因此撤回与刊发并发时只有两种完整顺序：
  - 刊发先提交且授权有效 → 刊发成功，之后撤回；已刊署名保留；
  - 撤回先提交 → 刊发在同一串行点之后读到 `active=0` → 整批拒绝。
- 每个接受/拒绝/撤回响应都携带 `order_seq`，可通过 `/api/admin/events` 审计。
- 所有状态在 SQLite 文件中提交；重启服务后，幂等记录、已刊标签/署名、下架状态和事件顺序都继续有效。

## 7. 巡展物流：纸单交接、保管推理、争议裁决与外运放行

实体作品在多家场馆间巡回，场馆断网时先在纸单上交接、复网后各自补录。后端沿用已开馆登记的作品，并新增“场馆（venue）”角色令牌承担各馆办理身份。

### 7.1 数据模型与合格规则

- 场馆登记后获得 `venue` 令牌；馆员也可通过 `POST /api/admin/tokens` 为已登记场馆补签。
- 馆员为参加巡展的作品登记：物流编号、起始场馆、起始入库单号。入库节点引用为 `intake:<入库单号>`。
- 一张交接纸单以“发出场馆 + 纸单号”共同识别，内容包含：作品、目的场馆、上一步的入库单号或交接纸单号。
- 发出方与接收方各自上报，允许先收录接收记录、也允许尚无前序纸单的单据存在；所有原始上报永久保留。
- 同一场馆就同一（发出场馆、纸单号）原样补报：返回首次收录凭据并带 `X-Idempotent-Replay: true`；改内容重报：`409 HANDOFF_REPORT_REUSED`。
- 上报配对状态 `match_state`：
  - `matched`：双方上报的目的场馆和前序编号都一致；
  - `content_conflict`：双方都参与但目的或前序不一致；
  - `sender_only` / `receiver_only`：只有一方上报；
  - `duplicate_sender` / `duplicate_receiver`：同一身份出现多张上报。
- **合格（qualified）** 交接需同时满足：双方 `matched`；前序引用能唯一解析；其有效前序节点合格且该节点保管方正是本单发出方。合格性按不动点计算，断链后的单据永不合格。
- 从入库根节点沿合格交接确定保管方。某个节点有两张及以上同样合格的后继单时，从该步起列为争议（`state=disputed`），返回最后一处无争议保管场馆；争议分支上的后续单据继续保留。这也覆盖“较早只有一张合格后继、后来补来另一张”的情形。
- 馆员可对争议节点裁决一张合格后继并记下原因；裁决后该前序单下只承认选中去向，其他去向及其后续单据标记 `on_deselected_branch` 供核查。裁决不可更改，随后沿选中分支按相同规则继续判断。

### 7.2 外运放行凭据

- 馆员可为一件**当前无争议**作品向其保管场馆签发外运放行凭据；同一作品同一时刻至多一张待用（`active`）凭据。
- 只有凭据上的保管场馆可核销，且只能核销一次；已核销（`redeemed`）事实永久可查。
- 凭据签发时记录当时有效路径的 `path_fingerprint`。此后只要有效保管路径发生任何变化，或作品进入争议，尚未核销的凭据立即置为 `voided`；**即使之后裁决恢复到原路径，旧凭据也不恢复**。失效原因记为 `PATH_CHANGED` 或 `DISPUTE_OPENED`。
- 放行只记录正式外运的授权与核销；线下纸单交接仍照常收录，凭据失效不影响单据上报与核查。

### 7.3 馆员接口（librarian 令牌）

| 方法与路径 | 作用 |
|---|---|
| `POST /api/admin/venues` | 登记场馆办理身份，默认一次性返回场馆令牌（`issue_token:false` 可只登记） |
| `GET /api/admin/venues` | 列出场馆及登记作品数、凭据数 |
| `POST /api/admin/tour-works` | 登记巡展作品（`work_id`、`logistics_number`、`start_venue_id`、`intake_number`） |
| `GET /api/admin/tour-works` | 全部巡展作品的保管摘要 |
| `GET /api/admin/tour-works/{work_id}` | 单作品全量视图：有效路径、争议、全部交接配对与原始上报、裁决、放行凭据 |
| `POST /api/admin/tour-works/{work_id}/adjudications/{node_ref}` | 对争议节点裁决；body：`chosen_paper_number`、`reason`；`node_ref` 为 `intake:<单号>` 或 `handoff:<纸单号>` |
| `POST /api/admin/tour-works/{work_id}/release-permits` | 签发一张待用外运放行凭据 |
| `GET /api/admin/release-permits?work_id=&venue_id=` | 凭据查询，可按作品/场馆过滤 |

### 7.4 场馆自身接口（venue 令牌，场馆身份由令牌决定）

| 方法与路径 | 作用 |
|---|---|
| `POST /api/venues/me/handoff-reports` | 上报一张纸单；只有本单发出方或其指定接收方可上报 |
| `GET /api/venues/me/handoffs` | 本站参与（上报、发出或接收）的全部交接上报 |
| `GET /api/venues/me/custody` | 本站当前无争议保管的作品 |
| `GET /api/venues/me/release-permits` | 本馆的放行凭据（含待用、失效、已核销） |
| `POST /api/venues/me/release-permits/{permit_id}/redeem` | 保管场馆核销一次凭据 |

上报请求体示例：

```json
{
  "work_id": "w-lantern",
  "paper_number": "ZD-201",
  "sender_venue_id": "v-center",
  "destination_venue_id": "v-east",
  "predecessor_ref": "RK-100"
}
```

`predecessor_ref` 可填起始入库单号或上一张交接纸单号；无前序时可省略或传 `null`，单据先以“待核查”收录。响应带 `match_state`、`qualified`、`on_active_path`、`on_deselected_branch`，以及本次上报触发失效的 `voided_permit_ids`。

### 7.5 权限边界、并发与重启

- 场馆令牌只能访问本站参与的单据、本站无争议保管的作品和本馆凭据；不能访问馆员对应表或其他场馆数据。参观团（group）和作者（author）令牌的图录权限保持原样，二者均不能访问物流接口。
- 所有补报、裁决、签发与核销都在 SQLite `BEGIN IMMEDIATE` 写事务中执行，写锁把并发事务排成一个完整先后顺序；每个写操作在全局 `events.seq` 中留痕，可经 `GET /api/admin/events` 审计。
- 全部状态落在 SQLite；重启后上报凭据、配对结果、裁决、保管路径、凭据状态与事件顺序继续有效。旧版本数据库首次启动时自动迁移：`tokens` 表加入 `venue` 角色与 `venue_id` 列，既有令牌不受影响。

## 8. 联展入场：线上整团预约与断网散客放行

联展按场次接待参观团，同时给现场散客留名额。入口断网时入场台仍能放行散客，线上也继续接受预约。入场域复用本服务的令牌、事件顺序与 SQLite 写事务，新增独立模块 `admission_service.py` 和离线工具 `station_console.py`。

### 8.1 容量与名额占用规则

- 馆员开设场次并设定总人数上限 `capacity`，再把其中一部分**分批授权**给指定入场台。一批授权从签发起即占用名额，覆盖「已接待散客」与「仍能放行的人数」两部分。
- 不变量（在 `BEGIN IMMEDIATE` 写锁内重算，预约/授权/补传并发也不会超发）：

  ```text
  线上已确认预约人数 + Σ 各批仍占用名额 <= 场次上限
  批次仍占用名额 = 授权名额 − 该批累计交回名额
  对每批：已入场人数 + 累计交回名额 <= 授权名额
  ```

- 交回只能释放**未用名额**，已经用来放人的名额不能再交回。
- 参观团用已有 group 身份按人数预约，一笔预约整团确认、可取消（取消立即释放），团员只能查办本团预约。
- 入场台由馆员登记办理身份（独立于物流场馆的 `venue` 令牌，身份映射在 `adm_station_tokens`），只能取得和上报发给**本站本台**的授权。

### 8.2 断网本地办理（持久工作区）

每台以一个持久本地工作区（独立 SQLite 目录）办理，完全不依赖网络：

```bash
# 初始化并绑定本台
python3 -I station_console.py --workspace ./ws-east init \
    --station-id st-east --station-name 东门入场台

# 馆员授权接口返回带 HMAC 签名的授权包，离线台校验后加载；
# 加载同一批授权两次不增加余额（原样幂等）
python3 -I station_console.py --workspace ./ws-east load-batch --auth-file b1.json

# 登记一次散客入场（批次内流水号自动递增、唯一）
python3 -I station_console.py --workspace ./ws-east admit --batch b1 --people 4

# 交回任意未用余量，本地立即扣减放行资格；交回单含办理至该笔的
# 已接待人数 admitted_to_this_point 与累计交回 cumulative_returned
python3 -I station_console.py --workspace ./ws-east return --batch b1 --amount 2

# 结班：交回全部未用余量并封批，结班单附该批完整流水号清单
python3 -I station_console.py --workspace ./ws-east close --batch b1

python3 -I station_console.py --workspace ./ws-east status
python3 -I station_console.py --workspace ./ws-east pending

# 也可启动断网本地 HTTP 入口（/local/admit、/local/return、/local/close、
# /local/status、/local/pending）
python3 -I station_console.py --workspace ./ws-east serve-local --port 8091
```

### 8.3 恢复联网后的乱序补传裁决

```bash
# 把工作区全部未同步流水补传到中心服务，允许重复或乱序
python3 -I station_console.py --workspace ./ws-east sync \
    --server http://127.0.0.1:8080 --token <本台令牌>
```

裁决规则（全部在服务端写事务内完成，原始流水永久保留）：

- **可信入场台补交一笔交回单时，先按该单确认的累计交回数释放名额**，即使更早的入场明细还没传齐；释放出的名额立即可被线上预约占用。
- 交回单允许乱序；累计交回以收到过的最大快照为准。旧单迟到原样重放（带 `idempotent_replay`），**不会再次释放，也不会把已交回额度加回**。
- 同号原样补传幂等；**同号不同内容**返回 `409 EVENT_SEQ_REUSED`，原记录保留。
- **超量**（已入场 + 累计交回 > 授权名额）返回 `409 BATCH_QUOTA_EXCEEDED`；交回快照回退、交回单确认人数少于已收录入场明细等**与已收单据无法同时成立**的记录一律拒绝，原有有效记录照常保留。
- 结班单要求 `已接待 + 累计交回 = 授权名额`，并携带 `all_serials` 完整流水号清单。结班后该批不能再放人、不能再补交回，但清单内尚缺的较早**入场明细仍可照实补齐**；馆员据清单确认流水是否收齐（见总览 `closed_batches_missing_serials`）。

### 8.4 HTTP 接口

| 角色 | 方法与路径 | 作用 |
|---|---|---|
| 馆员 | `POST /api/admin/admission/sessions` | 开设场次（`session_id`、`name`、`capacity`） |
| 馆员 | `GET /api/admin/admission/sessions` / `.../{session_id}` | 场次列表 / 单场总览 |
| 馆员 | `POST /api/admin/admission/stations` | 登记入场台，一次性返回办理令牌 |
| 馆员 | `POST /api/admin/admission/batches` | 分批授权（`session_id`、`station_id`、`quota`，可选 `batch_id`），返回带签名授权包 |
| 馆员/入场台 | `GET /api/admin/admission/stations/{station_id}/batches` | 本站批次（入场台只能读本站，含签名授权包与服务端状态） |
| 参观团 | `POST /api/admission/bookings` | 整团预约（`session_id`、`party_size`，可选 `request_id` 幂等） |
| 参观团 | `GET /api/admission/me/bookings` | 只查本团预约 |
| 参观团 | `POST /api/admission/me/bookings/{booking_id}/cancel` | 取消预约（重复取消幂等） |
| 入场台 | `POST /api/stations/me/events` | 补传一笔流水（`admission` 或 `return`，结班单带 `is_final` 与 `all_serials`） |

场次总览 `GET /api/admin/admission/sessions/{session_id}` 返回：可预约人数 `available_for_booking`、线上预约人数 `online_booked`、授权总量 `authorized_total`、各批仍占用 `batch_still_held`、已上报入场人数 `reported_admitted`，以及每个批次的状态、已收/缺失流水号和 `closed_batches_missing_serials`（已结班但尚缺流水的批次）。

### 8.5 一键复跑

```bash
./examples/admission_demo.sh
# 或：python3 -I examples/admission_demo.py
```

脚本在临时目录启动全新服务并建立离线工作区，按顺序走通：馆员开场次/授权 → 断网本地放行散客、交回、结班 → **先只补交回单、释放名额立即被参观团预约** → 再补齐较早入场明细与结班单（缺流水提示从有到无）→ 旧单迟到幂等、同号改内容/超量/互斥记录被拒且原记录保留 → 服务与工作区重启续办 → 并发预约不超发。

## 9. 巡展撤场受潮隔离：不确定转用链、保守判定与外运资格联动

撤场发现作品受潮，而搬运衬垫曾在不同作品间重复使用。后端沿用第 7 节已登记的巡展作品、场馆令牌、事件顺序、SQLite 写事务与外运放行凭据流程，新增独立模块 `moisture_service.py` 和一组**仅馆员**可写/可查的接口；受潮记录与受潮链不对场馆、参观团、作者令牌开放，场馆仍通过第 7.4 节接口查办本站放行凭据。

### 9.1 三类现场记录与编号规则

时间一律为 **UTC 整数分钟**（JSON 整数；拒绝浮点、字符串和布尔）。

| 记录 | 关键字段 | 时间含义 |
|---|---|---|
| 确定受潮 `confirmed_damp` | `record_id`、`work_id`、`minute`、`note?` | 作品在该精确分钟被确认受潮 |
| 衬垫转用 `padding_transfer` | `transfer_id`、`source_work_id`、`target_work_id`、`range_start`、`range_end`、`note?` | 一条记录只描述一次转用；真实分钟在首尾均包含的整数区间内，单分钟区间即精确时刻；源/目标必须是不同的已登记巡展作品 |
| 干燥完成 `dry_completion` | `record_id`、`work_id`、`minute`、`note?` | 作品在该精确分钟完成检查与干燥处理 |
| 范围订正 `padding_transfer_correction` | `correction_id`、路径中的 `transfer_id`、`range_start`、`range_end`、`reason` | 用新证据把**当前有效范围**收窄为其子区间；每条订正有独立唯一编号 |

- 每条录入/订正的编号由馆员提供，对规范化内容计算 SHA-256 并落库；**同编号原样重送返回首次结果**（HTTP 状态码与响应体都保存，带 `X-Idempotent-Replay: true`），**同编号搭配不同内容返回 `409 MOISTURE_RECORD_ID_REUSED`**。
- 记录可以晚到（按事件分钟参与推理，与录入先后无关）；订正只改变该转用的当前有效范围，`padding_transfers` 上永久保留 `original_start/original_end`，订正表保留每次 `previous_*` 与 `new_*`，原始范围和历次订正均可经记录接口与转用详情核查。

### 9.2 馆方保守判定的精确语义

对一组记录，先为每条转用记录在其**当前有效区间**内选择一个具体分钟，得到一种完整的时刻安排；逐分钟按固定顺序推进：

```text
每分钟 t：
  1. 干燥完成记录（minute = t）：相关作品解除“当时已存在”的受潮（状态置干）；
  2. 确定受潮记录（minute = t）：相关作品在本分钟转为受潮；
  3. 转用事件（被安排在 t 的转用记录）：
     取干燥/确认之后、转用之前的受潮快照；
     若源作品在快照中受潮，则目标作品在本分钟末受潮。
```

- 同一分钟内通过衬垫**新受潮**的作品，最早下一分钟才能再向外传播：同分钟的多条转用使用同一快照，转用链不做分钟内级联。
- 同一分钟内，干燥（步骤 1）先于确定受潮（步骤 2）与转用（步骤 3）：刚完成干燥的作品可在同分钟被新的受潮确认或转用再次弄湿；干燥也不会清除同分钟稍后由转用到达的受潮。
- 作品被干燥后可以再次受潮；源作品之后被干燥，不会回溯清除此前已经传给别件的受潮——每件作品的状态沿时间线独立演化。
- **隔离判据（存在性，保守）**：对每件巡展作品 `w`，只要存在**至少一种**与全部现有记录（所有区间、精确时刻）相符的转用时刻安排，使 `w` 在所有事件结束后仍受潮，`w` 就进入隔离。不同作品的隔离链可以取自不同的可行安排。

实现上把候选受潮链写成「一条起因确定受潮记录 + 若干条互不重复的转用记录」，用整数区间集合增量传播链上事件可能采用的分钟，并按源作品的干燥分钟切分区间像元（精确表达干燥窗口与同分钟顺序）；找到可行链后逆推出一组具体采用时刻，再用与服务端同一份逐分钟语义的模拟器（`moisture_service.simulate_assignment`）复核整条安排。该算法已用数百组随机小实例与「枚举全部区间赋值」的暴力结果逐件比对一致（见 `tests/test_moisture.py`）。

### 9.3 受潮链举证

馆员查询隔离状态时，每个隔离作品都带一条可成立的 `chain`：

```json
{
  "work_id": "w-fan",
  "quarantined": true,
  "origin": {"record_id": "MD-001", "work_id": "w-painting", "minute": 29942460},
  "transfers": [
    {"transfer_id": "MT-001", "source_work_id": "w-painting", "target_work_id": "w-scroll",
     "registered_range": [29942400, 29942490], "effective_range": [29942400, 29942459],
     "adopted_minute": 29942460, "correction_id": "MC-001"},
    {"transfer_id": "MT-002", "source_work_id": "w-scroll", "target_work_id": "w-fan",
     "effective_range": [29942460, 29942520], "adopted_minute": 29942461}
  ],
  "adopted_assignment": {"MT-001": 29942460, "MT-002": 29942461},
  "simulator_verified": true
}
```

链上每个 `adopted_minute` 都落在该记录的有效区间内，并满足逐分钟先后约束（起因确认与第一跳可同分钟；相邻两跳若都来自转用则时刻严格递增；链上各源作品在“上一事件到达之后、本跳之前”没有会清除该受潮的干燥记录；末件之后若有更晚干燥则该链不成立，搜索会改走其他链）。

### 9.4 与外运放行凭据的联动

- 每次录入或订正都在 `BEGIN IMMEDIATE` 写事务内重算全量隔离：与事务前快照比较，凡**新进入隔离**的作品，其所有 `active` 放行凭据立即置为 `voided`，`void_reason = MOISTURE_QUARANTINE`，并写 `release_permit_voided` 事件；提交响应的 `voided_permit_ids` 明确告知。
- 隔离中的作品**不能新领**外运放行凭据：`POST /api/admin/tour-works/{work_id}/release-permits` 返回 `409 WORK_MOISTURE_QUARANTINED`（响应详情带受潮链，该接口为馆员专用）。
- 隔离中的作品**不能核销**凭据：场馆核销接口在同一串行点上重算隔离并返回 `409 WORK_MOISTURE_QUARANTINED`；为避免向场馆泄露受潮记录与链，场馆侧错误详情只含凭据/作品编号与失效原因。
- 隔离解除（订正使链不再成立、或补录干燥使起因被清除）后，**旧失效凭据不复活**；馆员按第 7.2 节现有规则重新申领（同一作品仍至多一张待用），由保管场馆核销一次；已核销事实与历史失效凭据照常查验。
- **隔离不改变保管归属**：`venues/me/custody` 与第 7 节保管路径推理完全不受受潮域影响；场馆令牌仍只能看本站单据、本站保管作品和本馆凭据。
- 受潮录入/订正与签发/核销竞争时，所有写操作仍由 SQLite 写锁排成完整先后顺序，每个结果都对应一个全局 `events.seq` 顺序；全部状态落 SQLite，重启后记录、订正历史、隔离结论、凭据状态与幂等结果继续有效。

### 9.5 HTTP 接口（均需 librarian 令牌）

| 方法与路径 | 作用 |
|---|---|
| `POST /api/admin/moisture/damp-records` | 录入确定受潮记录（`record_id`、`work_id`、`minute`、`note?`），返回首结果与当前隔离快照、本次新失效凭据 |
| `POST /api/admin/moisture/dry-records` | 录入检查/干燥完成记录（`record_id`、`work_id`、`minute`、`note?`） |
| `POST /api/admin/moisture/transfers` | 录入衬垫转用（`transfer_id`、`source_work_id`、`target_work_id`、`range_start`、`range_end`、`note?`） |
| `POST /api/admin/moisture/transfers/{transfer_id}/corrections` | 用 `correction_id` 提交范围收窄订正（`range_start`、`range_end`、`reason`） |
| `GET /api/admin/moisture/quarantine` | 全部巡展作品的隔离状态；隔离作品带可行受潮链 |
| `GET /api/admin/moisture/works/{work_id}/quarantine` | 单件作品隔离状态与链（作品须已登记巡展） |
| `GET /api/admin/moisture/records` | 三类记录全量列表；转用含原始范围、当前范围与全部订正 |
| `GET /api/admin/moisture/transfers/{transfer_id}` | 单条转用详情（含订正历史）及源/目标作品当前隔离状态 |

此外，第 7.3 节的 `GET /api/admin/tour-works` 列表每项新增 `moisture_quarantined` 布尔字段，`GET /api/admin/tour-works/{work_id}` 详情新增 `moisture_quarantine: {quarantined, chain}`，馆员在既有巡展视图里即可看到隔离状态与举证链。场馆接口与第 7.4 节保持不变。

### 9.6 复跑与测试

```bash
./examples/moisture_demo.sh
python3 -I -m unittest discover -s tests -p 'test_moisture.py' -v
```

`tests/test_moisture.py` 覆盖：同分钟顺序与不级联、干燥窗口与同分钟先后、干燥后再受潮与影响独立性、不确定区间的存在性判定与订正收窄、编号幂等/改内容拒绝/输入校验、与凭据签发/核销的联动和保管归属不变、HTTP 角色边界、受潮写入与签发/核销的并发完整顺序、重启续办，以及随机小实例对暴力枚举的一致性。

## 10. 文件结构

```text
catalog_service.py            # HTTP 服务、SQLite schema、图录推理与物流保管推理、受潮表与凭据隔离联动、幂等和并发逻辑
moisture_service.py           # 受潮隔离域：三类记录与编号幂等、不确定转用时刻的保守存在性推理、受潮链举证与逐分钟模拟器
admission_service.py          # 入场域：场次容量、整团预约、分批授权、断网流水乱序补传裁决
station_console.py            # 入场台离线办理工具（持久工作区、本地 HTTP 入口、恢复联网补传）
examples/demo.py              # 图录端到端复跑示例（自动启停服务、重启和并发）
examples/demo.sh             # demo.py 的 shell 入口
examples/logistics_demo.py    # 巡展物流乱序补报、争议裁决与凭据失效端到端示例
examples/logistics_demo.sh    # logistics_demo.py 的 shell 入口
examples/moisture_demo.py     # 撤场受潮隔离端到端示例：不确定转用链阻止外运、订正收窄后重新放行
examples/moisture_demo.sh     # moisture_demo.py 的 shell 入口
examples/admission_demo.py    # 入场域端到端示例：先收交回单释放名额→被预约→再补齐入场明细
examples/admission_demo.sh    # admission_demo.py 的 shell 入口
tests/test_catalog.py         # 图录算法、HTTP、幂等、边界、并发和重启测试
tests/test_logistics.py       # 物流保管推理、配对状态、争议裁决、凭据生命周期、迁移和并发测试
tests/test_moisture.py        # 受潮保守判定、受潮链、订正历史、幂等、凭据联动、权限、并发与重启测试
tests/test_admission.py       # 入场容量、预约、授权占用、乱序补传裁决、离线工作区和并发测试
README.md                     # 本文档
```

数据库默认路径为当前目录的 `catalog.db`，也可用 `--db` 或 `CATALOG_DB` 指定。WAL 文件和 `*-shm` 文件是 SQLite 正常运行文件；删除主数据库前应先停止服务。
