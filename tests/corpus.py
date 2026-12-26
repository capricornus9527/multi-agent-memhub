"""固定标注集。每项手工指定查询、唯一目标和同域近似干扰文档。"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
import random
import uuid

from memhub.search import index_version, recall

SCOPE = "评测项目"
REFERENCE_TIME = "2026-12-12T00:00:00.000000Z"
VARIANTS = ("unicode61", "trigram", "rrf", "weighted")

_CASES = [
    ("中文短词", "栈", "栈", "调用栈展开时保留局部变量", "函数调用追踪"),
    ("中文短词", "熵", "信息熵", "熵衡量事件的不确定性", "信息增益"),
    ("中文短词", "闩", "门闩", "闩结构用来保护内存页", "保护内存页"),
    ("中文短词", "刷盘", "刷盘", "刷盘之前先清空用户缓冲区", "刷写磁盘缓存"),
    ("中文短词", "限流", "动态限流", "生产接口采用令牌桶", "限制出站流量"),
    ("中文短词", "工单", "故障工单", "重复事件按指纹去重", "构建工件清单"),
    ("中文短词", "回滚", "事务回滚", "回滚时释放写锁", "事务滚动"),
    ("中文短词", "归档", "冷数据归档", "每周转存以节省主盘空间", "季度文档整理"),
    ("中文短词", "断言", "启动断言", "断言版本号与数据库一致", "启动诊断"),
    ("中文短词", "分片", "水平分片", "大表按租户分片", "租户分区"),
    ("中文短词", "配额", "用户配额", "根据配额控制并发数", "额外并发"),
    ("中文短词", "轮转", "日志轮转", "保留最近三代日志", "日志转存"),
    ("中文长句", "如何避免消息重复消费", "消息去重", "使用幂等键避免消息重复消费", "消息消费顺序"),
    ("中文长句", "浏览器无法恢复会话", "客户端排查", "浏览器无法恢复会话时检查凭据", "恢复命令行会话"),
    ("中文长句", "人工编辑与数据库冲突", "冲突判定", "人工编辑与数据库冲突应保留两个副本", "数据库连接冲突"),
    ("中文长句", "长事务阻塞检查点", "检查点迟滞", "排查长事务阻塞检查点的情况", "事务提交阻塞"),
    ("中文长句", "中文路径读取失败", "路径编码", "处理中文路径读取失败要启用转义", "英文路径读取失败"),
    ("中文长句", "同步文件时突然掉电", "同步恢复", "同步文件时突然掉电需回放意图", "文件同步顺序"),
    ("中文长句", "旧版本必须从索引移除", "索引原子性", "提交时旧版本必须从索引移除", "版本索引重建"),
    ("中文长句", "测试进程怎样隔离", "测试进程隔离", "每个测试进程使用独立目录隔离", "测试线程安全"),
    ("中文长句", "客户端自动重试策略", "重试间隔", "客户端自动重试策略包括指数退避", "服务端重试策略"),
    ("中文长句", "跨项目不能共享私有偏好", "偏好可见性", "跨项目不能共享私有偏好", "跨项目的公开偏好"),
    ("中文长句", "过去七天的交接记录", "最近交接", "过去七天的交接记录按时间排序", "过去一周的交接"),
    ("中文长句", "检查二进制输出编码", "输出编码", "检查二进制输出编码是否包含字节序标记", "输出格式检查"),
    ("英文", "stale snapshot", "snapshot policy", "reject stale snapshot during merge", "snapshot rotation"),
    ("英文", "adaptive timeout", "deadline", "set adaptive timeout for queues", "timeout vs adaptive retry timeout"),
    ("英文", "nested transaction", "transaction guard", "nested transaction requires savepoints", "nested exception"),
    ("英文", "worker starvation", "pool fairness", "avoid worker starvation", "starvation in worker pool"),
    ("英文", "graceful shutdown", "shutdown", "graceful shutdown on EOF", "shutdown timeout"),
    ("英文", "cache invalidation", "cache policy", "event driven cache invalidation", "invalidation of cache keys"),
    ("英文", "priority inversion", "scheduler", "guard against priority inversion", "task priority"),
    ("英文", "checksum mismatch", "validation", "checksum mismatch rejects the archive", "checksum algorithm"),
    ("英文", "directory watcher", "watcher", "directory watcher refreshes preview", "watcher directory permissions"),
    ("英文", "strict serialization", "wire format", "strict serialization of nonfinite numbers", "strict parsing"),
    ("英文", "bounded retries", "network", "bounded retries prevent overload", "bounded queue"),
    ("英文", "foreign key", "referential integrity", "enable foreign key checks", "primary key"),
    ("标识符", "HTTPServer2", "HTTPServer2", "第二版监听接口", "HTTP_Server_2"),
    ("标识符", "memory_recall", "查询入口", "调用 memory_recall 检索", "memory.recall"),
    ("标识符", "C++", "编译选项", "C++ 标准库", "C 编译环境"),
    ("标识符", "C#", "语言绑定", "C# 绑定层", "C 绑定层"),
    ("标识符", "foo.bar", "点号路径", "保留 foo.bar 的符号", "foo_bar"),
    ("标识符", "XMLParser9", "旧解析器", "只支持 XMLParser9", "XML_Parser9"),
    ("标识符", "readFile", "读取入口", "readFile 校验 BOM", "read_file"),
    ("标识符", "task_42", "任务槽", "task_42 的交接", "task42"),
    ("标识符", "api-v3", "新接口", "api-v3 返回结构", "api_v3"),
    ("标识符", "ns/worker", "命名空间", "ns/worker 通道", "ns.worker"),
    ("标识符", "ReplaceFileW", "原子替换", "使用 ReplaceFileW 发布", "replace_file_w"),
    ("标识符", "is_error", "业务错误", "保持 is_error 标志", "isError"),
    ("中英混合", "SQLite 写互斥", "并发保护", "SQLite 写互斥覆盖连接关闭", "写互斥时的 SQLite 写入"),
    ("中英混合", "JSON 报文解析", "读取报文", "JSON 报文解析保留中文", "JSON 模式解析"),
    ("中英混合", "事务 commit 失败", "事务失败", "事务 commit 失败后不得继续发布", "commit 日志"),
    ("中英混合", "WAL 文件增长", "存储排查", "WAL 文件增长时触发检查点", "WAL 恢复"),
    ("中英混合", "Windows 共享锁", "共享权限", "Windows 共享锁导致替换失败", "Windows 共享目录"),
    ("中英混合", "Markdown 标题", "文件格式", "Markdown 标题独立于正文", "Markdown 链接"),
    ("中英混合", "UTF-8 多行正文", "编码策略", "UTF-8 多行正文允许表情", "UTF-8 单行标题"),
    ("中英混合", "Python 子进程", "运行环境", "Python 子进程继承字符集", "Python 进程池"),
    ("中英混合", "MCP 工具列表", "协议发现", "MCP 工具列表应固定", "MCP 会话"),
    ("中英混合", "Web 审阅权限", "访问控制", "Web 审阅权限限本地访问", "Web 服务器"),
    ("中英混合", "token 预算", "输出长度", "token 预算包含统计值", "token 校验"),
    ("中英混合", "FTS 双路融合", "检索", "FTS 双路融合进行重排", "FTS 词项"),
]
_NEGATIVE = ('"', "*", "-", ":", "(", ")", "AND", "OR", "NOT", "NEAR", "^",
             '"qzxmissing" OR (^NEAR) - "zqvwx"*')
QUERIES = [(category, query, f"{i:032x}")
           for i, (category, query, *_) in enumerate(_CASES, 1)]
QUERIES.extend(("负例", query, None) for query in _NEGATIVE)


def seed_corpus(conn, count=1000, seed=42):
    """在测试库一次事务内建样本，含同域近似项、跨域精确项、同域旧版。"""
    rng = random.Random(seed)
    ids = random.Random(seed)
    anchor = datetime(2026, 1, 1, tzinfo=UTC)
    if count < 3 * len(_CASES):
        raise ValueError("样本数不足")

    def add(mid, scope, title, body, old=None):
        stamp = (anchor - timedelta(days=rng.randrange(180))).isoformat(
            timespec="microseconds").replace("+00:00", "Z")
        conn.execute("""INSERT INTO memory(mid,scope,kind,created_at,meta_updated_at,meta_device)
                        VALUES(?,?,'fact',?,?,'fixture')""", (mid, scope, stamp, stamp))
        prev = parent = None
        for rev, (heading, text) in enumerate(([old] if old else []) + [(title, body)], 1):
            vuid = str(uuid.UUID(int=ids.getrandbits(128), version=4))
            prev = conn.execute("""
                INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,actor,
                                    reason,created_at,vuid,parent_vuid,origin_device)
                VALUES(?,?,?,?,?,'[]',?,'fixture','seed',?,?,?,'fixture')
            """, (mid, rev, prev, heading, text, rng.random(), stamp, vuid, parent)).lastrowid
            parent = vuid
        index_version(conn, dict(vid=prev, title=title, body=body, tags_json="[]"))
        conn.execute("INSERT INTO md_outbox(mid,vid) VALUES(?,?)", (mid, prev))

    width = len(_CASES)
    for i, (_, query, title, body, foil) in enumerate(_CASES, 1):
        add(f"{i:032x}", SCOPE, title, body)
        add(f"{i + width:032x}", "旁路项目", query, body)
        add(f"{i + 2 * width:032x}", SCOPE, foil, "候选方案", old=(query, body))

    modules = ["网关", "调度", "部署", "队列", "连接", "会话", "索引", "审计", "用户", "实验"]
    tasks = ["故障排查", "任务排序", "超时设置", "缓存策略", "路径检查", "版本切换", "迁移指南", "重建计划"]
    contexts = ["磁盘", "输入", "异常", "日志", "数据", "压力", "服务", "流量", "线程", "测试"]
    for i in range(3 * width + 1, count + 1):
        topic = rng.choice(modules) + rng.choice(tasks)
        text = f"在{rng.choice(contexts)}模块执行第 {i} 轮验证，参考 batch_{rng.randrange(256)}"
        add(f"{i:032x}", SCOPE, topic, text)


def evaluate(conn, *, now=REFERENCE_TIME):
    metrics = {}
    superseded = {r[0] for r in conn.execute(
        "SELECT supersedes FROM version WHERE supersedes IS NOT NULL")}
    for variant in VARIANTS:
        hits = defaultdict(list)
        rr, exact = [], []
        scope = history = false_positives = 0
        for category, query, target in QUERIES:
            items = recall(conn, SCOPE, query, variant=variant, token_budget=65536,
                           reference_time=now)["items"]
            scope += sum(item["scope"] != SCOPE for item in items)
            history += sum(item["is_superseded"] or item["vid"] in superseded for item in items)
            if target is None:
                false_positives += bool(items)
                continue
            rank = next((n for n, item in enumerate(items, 1) if item["mid"] == target), 0)
            rr.append(1 / rank if rank else 0.0)
            hits[category].append(1 <= rank <= 5)
            if category == "标识符":
                exact.append(rank == 1)
        metrics[variant] = dict(
            recall_at_5=sum(map(sum, hits.values())) / len(rr),
            mrr_at_10=sum(rr) / len(rr), identifier_top1=sum(exact) / len(exact),
            per_class={key: sum(values) / len(values) for key, values in hits.items()},
            leaked_scope=scope, leaked_history=history, false_positives=false_positives,
        )
    return metrics
