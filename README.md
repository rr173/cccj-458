# 青少年工艺联展图录刊发后端

用 Python 标准库 + SQLite 实现的 HTTP 服务，支持按参观团分批刊发/更新图录、作者署名授权、团间知识隔离、匿名性检查、请求幂等、下架后事实保留、重启续办以及并发操作的完整顺序。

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

## 7. 文件结构

```text
catalog_service.py          # HTTP 服务、SQLite schema、推理、幂等和并发逻辑
examples/demo.py             # 端到端复跑示例（自动启停服务、重启和并发）
examples/demo.sh            # demo.py 的 shell 入口
tests/test_catalog.py       # 算法、HTTP、幂等、边界、并发和重启测试
README.md                   # 本文档
```

数据库默认路径为当前目录的 `catalog.db`，也可用 `--db` 或 `CATALOG_DB` 指定。WAL 文件和 `*-shm` 文件是 SQLite 正常运行文件；删除主数据库前应先停止服务。
