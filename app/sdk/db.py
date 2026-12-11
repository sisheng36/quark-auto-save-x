import os
import sqlite3
import time
import threading
import re
from functools import wraps



# 建表/迁移（DDL）每进程每库只执行一次的登记表。
# 保存配置、任务列表等热路径会反复 new RecordDB()/CalendarDB()（实测一次保存上千次），
# 每次都跑一遍建表语句 + 字段迁移会带来秒级开销，因此 DDL 只做一次。
# key = (类名, 绝对路径, 文件 inode)：数据库文件被替换/重建（inode 变化）时会重新建表。
_SCHEMA_READY = {}
_SCHEMA_READY_LOCK = threading.Lock()


def _schema_key(instance, db_path):
    try:
        inode = os.stat(db_path).st_ino
    except OSError:
        inode = None
    return (type(instance).__qualname__, os.path.abspath(db_path), inode)


def _schema_is_ready(instance, db_path):
    return _schema_key(instance, db_path) in _SCHEMA_READY


def _mark_schema_ready(instance, db_path):
    _SCHEMA_READY[_schema_key(instance, db_path)] = True


def _open_and_migrate(instance, db_path, init_schema):
    """建立连接并设置 PRAGMA；需要建表/迁移时在锁内执行一次 init_schema(cursor)。

    RecordDB / CalendarDB 的连接与建表流程完全一致，这里合并成一处，避免两份实现走偏。
    """
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    # 创建数据库连接，设置超时时间为5秒
    instance.conn = sqlite3.connect(
        db_path,
        check_same_thread=False,
        timeout=5.0
    )
    cursor = instance.conn.cursor()
    cursor.execute('PRAGMA synchronous=NORMAL')  # 每连接设置，开销极小
    cursor.execute('PRAGMA busy_timeout=5000')  # 设置忙等待超时为5秒
    # 建表/迁移只做一次：热路径会 new 上千次 DB 对象，重复跑 DDL 会带来秒级开销
    if _schema_is_ready(instance, db_path):
        return
    with _SCHEMA_READY_LOCK:
        if _schema_is_ready(instance, db_path):
            return
        cursor.execute('PRAGMA journal_mode=WAL')  # 库级设置，只需一次
        with instance.conn:
            init_schema(cursor)
        _mark_schema_ready(instance, db_path)

def normalize_save_path(path):
    """规范化任务保存路径，避免前导/重复/尾部斜杠造成任务串计。"""
    if path is None:
        return ''
    value = str(path).strip().replace('\\', '/')
    value = re.sub(r'/+', '/', value)
    if not value:
        return ''
    if not value.startswith('/'):
        value = '/' + value
    if len(value) > 1:
        value = value.rstrip('/')
    return value


def record_belongs_to_task_path(record_save_path, record_task_save_path, task_save_path, same_name_count=1):
    """优先使用记录的任务原路径，旧记录按实际目录或唯一任务名归属。"""
    task_path = normalize_save_path(task_save_path)
    owner_path = normalize_save_path(record_task_save_path)
    if owner_path:
        return owner_path == task_path

    record_path = normalize_save_path(record_save_path)
    if not record_path:
        return same_name_count == 1
    return bool(task_path and (record_path == task_path or record_path.startswith(task_path.rstrip('/') + '/')))


def save_path_matches(record_path, task_path):
    """判断转存记录路径是否属于任务保存目录（包含其子目录）。"""
    return record_belongs_to_task_path(record_path, None, task_path, same_name_count=0)


def compute_calendar_refresh_schedule(now_ts, last_ts, interval_seconds):
    """计算是否应立即刷新，以及距离下次周期触发的秒数。

    返回 (run_now: bool, delay_seconds: int|None)。周期关闭时 delay_seconds 为 None。
    """
    try:
        interval_seconds = int(interval_seconds)
    except Exception:
        interval_seconds = 0
    if interval_seconds <= 0:
        return False, None
    try:
        last_ts = int(last_ts or 0)
    except Exception:
        last_ts = 0
    try:
        now_ts = float(now_ts)
    except Exception:
        now_ts = 0
    if last_ts <= 0 or (now_ts - last_ts) >= interval_seconds:
        return True, interval_seconds
    remaining = int(interval_seconds - (now_ts - last_ts))
    if remaining < 1:
        return True, interval_seconds
    return False, remaining


# 数据库操作重试装饰器
def retry_on_locked(max_retries=3, base_delay=0.1):
    """数据库操作重试装饰器，用于处理 database is locked 错误"""
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except sqlite3.OperationalError as e:
                    if "database is locked" in str(e).lower():
                        last_exception = e
                        if attempt < max_retries - 1:
                            # 指数退避：延迟时间递增
                            delay = base_delay * (2 ** attempt)
                            time.sleep(delay)
                            continue
                    raise
                except Exception:
                    raise
            # 如果所有重试都失败，抛出最后一个异常
            if last_exception:
                raise last_exception
        return wrapper
    return decorator

class RecordDB:
    # 写操作仅按明确目录归属匹配，无路径的旧记录没有可验证的任务键。
    _TASK_RECORD_SCOPE = 'record_belongs_to_task_path(save_path, task_save_path, ?, 0)'

    def __init__(self, db_path="config/data.db"):
        self.db_path = db_path
        self.conn = None
        self.init_db()
    
    def init_db(self):
        # 连接/PRAGMA 每次执行，建表迁移每进程每库只做一次（见 _open_and_migrate）
        _open_and_migrate(self, self.db_path, self._init_db_schema)
        self.conn.create_function('normalize_save_path', 1, normalize_save_path, deterministic=True)
        self.conn.create_function('record_belongs_to_task_path', 4, record_belongs_to_task_path, deterministic=True)

    def _init_db_schema(self, cursor):
        # 在检查旧字段前锁定写事务，避免两个进程同时迁移同一数据库。
        cursor.execute('BEGIN IMMEDIATE')
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS transfer_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_time INTEGER NOT NULL,
            task_name TEXT NOT NULL,
            original_name TEXT NOT NULL,
            renamed_to TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            duration TEXT,
            resolution TEXT,
            modify_date INTEGER NOT NULL,
            file_id TEXT,
            file_type TEXT,
            save_path TEXT,
            task_save_path TEXT
        )
        ''')

        columns = {column[1] for column in cursor.execute('PRAGMA table_info(transfer_records)')}
        if 'save_path' not in columns:
            cursor.execute('ALTER TABLE transfer_records ADD COLUMN save_path TEXT')
        if 'task_save_path' not in columns:
            cursor.execute('ALTER TABLE transfer_records ADD COLUMN task_save_path TEXT')

        cursor.execute('''
        CREATE TABLE IF NOT EXISTS task_transfer_destinations (
            task_name TEXT NOT NULL,
            task_save_path TEXT NOT NULL,
            effective_save_path TEXT NOT NULL,
            rule_id TEXT NOT NULL DEFAULT '',
            rule_name TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (task_name, task_save_path)
        )
        ''')

        cursor.execute('''
        CREATE TABLE IF NOT EXISTS task_transfer_moves (
            task_name TEXT NOT NULL,
            task_save_path TEXT NOT NULL,
            source_path TEXT NOT NULL,
            target_path TEXT NOT NULL,
            source_fid TEXT NOT NULL,
            rule_id TEXT NOT NULL DEFAULT '',
            rule_name TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (task_name, task_save_path)
        )
        ''')

    def close(self):
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass
    
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_destinations(self):
        """读取固定目的地，以 (任务名, 规范化的任务原路径) 为键。"""
        cursor = self.conn.cursor()
        cursor.row_factory = sqlite3.Row
        cursor.execute('SELECT * FROM task_transfer_destinations')
        return {(row['task_name'], row['task_save_path']): dict(row) for row in cursor}

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_destination(self, task_name, task_save_path):
        """读取指定任务的固定目的地。"""
        cursor = self.conn.cursor()
        cursor.row_factory = sqlite3.Row
        cursor.execute(
            'SELECT * FROM task_transfer_destinations WHERE task_name = ? AND task_save_path = ?',
            (str(task_name or '').strip(), normalize_save_path(task_save_path)),
        )
        row = cursor.fetchone()
        return dict(row) if row is not None else None

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def pin_task_destination(self, task_name, task_save_path, effective_save_path,
                             rule_id='', rule_name='', reason='', replace=False):
        """写入目的地，并返回实际保存的行。

        replace=False 保留首次写入的结论；replace=True 覆盖旧行，仅供调用方
        在上一轮结论属于可重试失败（见 transfer_classification.RETRYABLE_DESTINATION_REASONS）
        时重新判定使用。
        """
        name = str(task_name or '').strip()
        path = normalize_save_path(task_save_path)
        conflict = 'DO UPDATE SET' if replace else 'DO NOTHING'
        if replace:
            conflict += (' effective_save_path = excluded.effective_save_path,'
                         ' rule_id = excluded.rule_id, rule_name = excluded.rule_name,'
                         ' reason = excluded.reason')
        with self.conn:
            self.conn.execute(
                'INSERT INTO task_transfer_destinations '
                '(task_name, task_save_path, effective_save_path, rule_id, rule_name, reason) '
                'VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (task_name, task_save_path) ' + conflict,
                (name, path, normalize_save_path(effective_save_path), rule_id or '', rule_name or '', reason or ''),
            )
            return self.get_task_destination(name, path)

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_task_destination(self, task_name, task_save_path=None):
        """删除指定任务键的固定目的地，省略路径时删除同名的全部目的地。"""
        name = str(task_name or '').strip()
        with self.conn:
            if task_save_path is None:
                cursor = self.conn.execute('DELETE FROM task_transfer_destinations WHERE task_name = ?', (name,))
            else:
                cursor = self.conn.execute(
                    'DELETE FROM task_transfer_destinations WHERE task_name = ? AND task_save_path = ?',
                    (name, normalize_save_path(task_save_path)),
                )
            return cursor.rowcount

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def rename_task_destination(self, old_task_name, new_task_name, task_save_path):
        """原子迁移固定目的地与有明确归属的记录，新键已有目的地时保留两边。"""
        old_name = str(old_task_name or '').strip()
        new_name = str(new_task_name or '').strip()
        path = normalize_save_path(task_save_path)
        if not old_name or not new_name or old_name == new_name:
            return False

        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            if self.get_task_destination(new_name, path) is not None:
                return False
            pin = self.conn.execute(
                'UPDATE task_transfer_destinations SET task_name = ? WHERE task_name = ? AND task_save_path = ?',
                (new_name, old_name, path),
            )
            records = self.conn.execute(
                f'UPDATE transfer_records SET task_name = ? WHERE task_name = ? AND {self._TASK_RECORD_SCOPE}',
                (new_name, old_name, path),
            )
            return bool(pin.rowcount or records.rowcount)

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_transfer_moves(self):
        """读取未完成的目录迁移，以 (任务名, 规范化的任务原路径) 为键。"""
        cursor = self.conn.cursor()
        cursor.row_factory = sqlite3.Row
        cursor.execute('SELECT * FROM task_transfer_moves')
        return {(row['task_name'], row['task_save_path']): dict(row) for row in cursor}

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_transfer_move(self, name, original):
        """读取指定任务尚未完成的目录迁移。"""
        cursor = self.conn.cursor()
        cursor.row_factory = sqlite3.Row
        cursor.execute(
            'SELECT * FROM task_transfer_moves WHERE task_name = ? AND task_save_path = ?',
            (str(name or '').strip(), normalize_save_path(original)),
        )
        row = cursor.fetchone()
        return dict(row) if row is not None else None

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def begin_task_transfer_move(self, name, original, *, source_path, target_path, source_fid,
                                 rule_id='', rule_name=''):
        """在操作网盘前提交迁移日志，同一任务的重试沿用原日志。"""
        name = str(name or '').strip()
        original = normalize_save_path(original)
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            pending = self.get_task_transfer_move(name, original)
            if pending is not None:
                return pending

            source = normalize_save_path(source_path)
            target = normalize_save_path(target_path)
            fid = str(source_fid) if source_fid is not None else ''
            if not name or not source or source != original:
                raise ValueError('任务或源目录已变更，请重新预览')
            for path in (source, target):
                if not path or '\x00' in path or any(part.strip() in ('.', '..') for part in path.split('/')):
                    raise ValueError('迁移目录无效')
            if save_path_matches(target, source) or save_path_matches(source, target):
                raise ValueError('迁移目录与源目录重叠')
            if not fid.strip():
                raise ValueError('缺少源目录 FID')

            pin = self.get_task_destination(name, original)
            if pin is not None and normalize_save_path(pin['effective_save_path']) != source:
                raise ValueError('任务的固定目录已变更，请重新预览')
            self.conn.execute(
                'INSERT INTO task_transfer_moves '
                '(task_name, task_save_path, source_path, target_path, source_fid, rule_id, rule_name) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (name, original, source, target, fid,
                 str(rule_id) if rule_id is not None else '', str(rule_name) if rule_name is not None else ''),
            )
            return self.get_task_transfer_move(name, original)

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def finish_task_transfer_move(self, name, original, *, target_path, source_fid):
        """网盘确认迁移后，原子切换固定目录、迁移历史并删除日志。"""
        name = str(name or '').strip()
        original = normalize_save_path(original)
        target = normalize_save_path(target_path)
        fid = str(source_fid) if source_fid is not None else ''
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            pending = self.get_task_transfer_move(name, original)
            pin = self.get_task_destination(name, original)
            if pending is None:
                if target and pin is not None and normalize_save_path(pin['effective_save_path']) == target:
                    return pin
                raise ValueError('任务没有未完成的目录迁移')
            if pending['target_path'] != target or pending['source_fid'] != fid:
                raise ValueError('迁移目标目录或源目录 FID 与日志不一致')
            source = pending['source_path']
            if pin is not None and normalize_save_path(pin['effective_save_path']) != source:
                raise ValueError('任务的固定目录已变更')

            self.conn.execute('''
                INSERT INTO task_transfer_destinations
                    (task_name, task_save_path, effective_save_path, rule_id, rule_name, reason)
                VALUES (?, ?, ?, ?, ?, 'matched')
                ON CONFLICT (task_name, task_save_path) DO UPDATE SET
                    effective_save_path = excluded.effective_save_path,
                    rule_id = excluded.rule_id,
                    rule_name = excluded.rule_name,
                    reason = excluded.reason
                ''', (name, original, target, pending['rule_id'], pending['rule_name']))
            # 旧转存记录补上任务归属，一般改名记录沿用原归属以供撤销。
            self.conn.execute('''
                UPDATE transfer_records
                SET save_path = :target || substr(normalize_save_path(save_path), length(:source) + 1),
                    task_save_path = CASE
                        WHEN task_name <> 'rename' AND normalize_save_path(task_save_path) = '' THEN :original
                        ELSE task_save_path
                    END
                WHERE (task_name = :name OR task_name = 'rename')
                  AND normalize_save_path(task_save_path) IN ('', :original)
                  AND record_belongs_to_task_path(save_path, NULL, :source, 0)
                ''', {'name': name, 'original': original, 'source': source, 'target': target})
            self.conn.execute(
                'DELETE FROM task_transfer_moves WHERE task_name = ? AND task_save_path = ?', (name, original),
            )
            return self.get_task_destination(name, original)

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def abort_task_transfer_move(self, name, original, *, target_path, source_fid):
        """仅在调用方确认网盘未移动目录时，删除完全匹配的迁移日志。"""
        fid = str(source_fid) if source_fid is not None else ''
        with self.conn:
            cursor = self.conn.execute(
                'DELETE FROM task_transfer_moves WHERE task_name = ? AND task_save_path = ? '
                'AND target_path = ? AND source_fid = ?',
                (str(name or '').strip(), normalize_save_path(original), normalize_save_path(target_path), fid),
            )
            return cursor.rowcount == 1

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def add_record(self, task_name, original_name, renamed_to, file_size, modify_date,
                   duration="", resolution="", file_id="", file_type="", save_path="", transfer_time=None,
                   *, task_save_path=''):
        """添加一条转存记录，分别存储文件实际目录和任务原路径。"""
        cursor = self.conn.cursor()
        now_ms = int(time.time() * 1000) if transfer_time is None else transfer_time
        cursor.execute(
            'INSERT INTO transfer_records (transfer_time, task_name, original_name, renamed_to, file_size, '
            'duration, resolution, modify_date, file_id, file_type, save_path, task_save_path) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (now_ms, task_name, original_name, renamed_to, file_size, duration, resolution, modify_date,
             file_id, file_type, save_path, normalize_save_path(task_save_path) or None),
        )
        self.conn.commit()
        return cursor.lastrowid
    
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def update_renamed_to(self, file_id, original_name, renamed_to, task_name="", save_path="", *,
                          task_save_path='', match_save_path=''):
        """更新最近一条匹配记录。save_path 为新实际目录，两个路径关键字用于筛选。"""
        conditions = []
        params = []
        for field, value in (('file_id', file_id), ('original_name', original_name), ('task_name', task_name)):
            if value:
                conditions.append(f'{field} = ?')
                params.append(value)
        if not conditions:
            return 0

        task_path = normalize_save_path(task_save_path)
        if task_path:
            conditions.append(self._TASK_RECORD_SCOPE)
            params.append(task_path)
        actual_path = normalize_save_path(match_save_path)
        if actual_path:
            conditions.append('normalize_save_path(save_path) = ?')
            params.append(actual_path)

        changes = ['renamed_to = ?']
        values = [renamed_to]
        if save_path:
            changes.append('save_path = ?')
            values.append(save_path)
        with self.conn:
            cursor = self.conn.execute(
                f"UPDATE transfer_records SET {', '.join(changes)} WHERE id = ("
                f"SELECT id FROM transfer_records WHERE {' AND '.join(conditions)} "
                "ORDER BY transfer_time DESC LIMIT 1)",
                values + params,
            )
            return cursor.rowcount
    
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_records(self, page=1, page_size=20, sort_by="transfer_time", order="desc", 
                   task_name_filter="", keyword_filter="", exclude_task_names=None,
                   task_name_list=None, ids_only=False):
        """获取转存记录列表，支持分页、排序和筛选
        
        Args:
            page: 当前页码
            page_size: 每页记录数
            sort_by: 排序字段
            order: 排序方向（asc/desc）
            task_name_filter: 任务名称筛选条件（精确匹配）
            keyword_filter: 关键字筛选条件（模糊匹配任务名、转存为名称）
            exclude_task_names: 需要排除的任务名称列表
            task_name_list: 任务名称集合（包含多个任务名时使用IN筛选）
        """
        cursor = self.conn.cursor()
        offset = (page - 1) * page_size
        
        # 构建SQL查询
        valid_columns = ["transfer_time", "task_name", "original_name", "renamed_to", 
                         "file_size", "duration", "resolution", "modify_date", "save_path"]
        
        if sort_by not in valid_columns:
            sort_by = "transfer_time"
        
        order_direction = "DESC" if order.lower() == "desc" else "ASC"
        
        # 构建筛选条件
        where_clauses = []
        params = []
        
        if task_name_filter:
            where_clauses.append("task_name = ?")
            params.append(task_name_filter)
        
        if keyword_filter:
            where_clauses.append("(task_name LIKE ? OR renamed_to LIKE ?)")
            params.append(f"%{keyword_filter}%")
            params.append(f"%{keyword_filter}%")
        
        if exclude_task_names:
            where_clauses.append("task_name NOT IN ({})".format(",".join(["?" for _ in exclude_task_names])))
            params.extend(exclude_task_names)
        
        if task_name_list:
            placeholders = ",".join(["?" for _ in task_name_list])
            where_clauses.append(f"task_name IN ({placeholders})")
            params.extend(task_name_list)
        
        where_clause = " AND ".join(where_clauses)
        where_sql = f"WHERE {where_clause}" if where_clause else ""
        
        # 获取筛选后的总记录数
        count_sql = f"SELECT COUNT(*) FROM transfer_records {where_sql}"
        cursor.execute(count_sql, params)
        total_records = cursor.fetchone()[0]
        
        # 仅返回 ID 列表（用于全选等场景，跳过分页与排序）
        if ids_only:
            query_sql = f"SELECT id FROM transfer_records {where_sql}"
            cursor.execute(query_sql, params)
            ids = [row[0] for row in cursor.fetchall()]
            total_pages = (total_records + page_size - 1) // page_size if total_records > 0 else 1
            return {
                "ids": ids,
                "pagination": {
                    "total_records": total_records,
                    "total_pages": total_pages,
                    "current_page": page,
                    "page_size": page_size
                }
            }
        
        # 获取分页数据
        if sort_by in ["task_name", "original_name", "renamed_to"]:
            # 对于需要拼音排序的字段，先获取所有数据然后在Python中进行拼音排序
            query_sql = f"SELECT * FROM transfer_records {where_sql}"
            cursor.execute(query_sql, params)
            all_records = cursor.fetchall()

            # 使用拼音排序
            from utils.pinyin_sort import get_filename_pinyin_sort_key

            # 根据排序字段选择对应的索引
            field_index_map = {
                "task_name": 2,      # task_name字段索引
                "original_name": 3,  # original_name字段索引
                "renamed_to": 4      # renamed_to字段索引
            }
            field_index = field_index_map[sort_by]

            sorted_records = sorted(all_records, key=lambda x: get_filename_pinyin_sort_key(x[field_index]), reverse=(order_direction == "DESC"))

            # 手动分页
            start_idx = offset
            end_idx = offset + page_size
            records = sorted_records[start_idx:end_idx]
        else:
            # 其他字段使用SQL排序
            query_sql = f"SELECT * FROM transfer_records {where_sql} ORDER BY {sort_by} {order_direction} LIMIT ? OFFSET ?"
            cursor.execute(query_sql, params + [page_size, offset])
            records = cursor.fetchall()
        
        # 将结果转换为字典列表
        columns = [col[0] for col in cursor.description]
        result = []
        for row in records:
            record = dict(zip(columns, row))
            result.append(record)
        
        # 计算总页数
        total_pages = (total_records + page_size - 1) // page_size if total_records > 0 else 1
        
        return {
            "records": result,
            "pagination": {
                "total_records": total_records,
                "total_pages": total_pages,
                "current_page": page,
                "page_size": page_size
            }
        }
    
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_record_by_id(self, record_id):
        """根据ID获取特定记录"""
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM transfer_records WHERE id = ?", (record_id,))
        record = cursor.fetchone()
        
        if record:
            columns = [col[0] for col in cursor.description]
            return dict(zip(columns, record))
        return None
    
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_record(self, record_id):
        """删除特定记录"""
        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM transfer_records WHERE id = ?", (record_id,))
        self.conn.commit()
        return cursor.rowcount

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_records_by_task(self, task_name, save_path=None):
        """删除任务历史并保留固定目的地。指定路径时仅删除归属于该任务键的记录。"""
        name = str(task_name or '').strip()
        if not name:
            return 0
        path = normalize_save_path(save_path)
        with self.conn:
            if path:
                cursor = self.conn.execute(
                    f'DELETE FROM transfer_records WHERE task_name = ? AND {self._TASK_RECORD_SCOPE}',
                    (name, path),
                )
            else:
                cursor = self.conn.execute('DELETE FROM transfer_records WHERE task_name = ?', (name,))
            return cursor.rowcount

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_records_by_save_path(self, save_path, include_subpaths=False):
        """根据保存路径查询记录
        
        Args:
            save_path: 要查询的保存路径
            include_subpaths: 是否包含子路径下的文件
            
        Returns:
            匹配的记录列表
        """
        cursor = self.conn.cursor()
        
        if include_subpaths:
            cursor.execute(
                'SELECT * FROM transfer_records WHERE record_belongs_to_task_path(save_path, NULL, ?, 0) '
                'ORDER BY transfer_time DESC',
                (save_path,),
            )
        else:
            # 精确匹配路径
            query = "SELECT * FROM transfer_records WHERE save_path = ? ORDER BY transfer_time DESC"
            cursor.execute(query, [save_path])
            
        records = cursor.fetchall()
        
        # 将结果转换为字典列表
        if records:
            columns = [col[0] for col in cursor.description]
            return [dict(zip(columns, row)) for row in records]
        return []


class CalendarDB:
    """追剧日历本地缓存数据库：剧、季、集信息本地化存储"""
    def __init__(self, db_path="config/data.db"):
        self.db_path = db_path
        self.conn = None
        self.init_db()

    def init_db(self):
        # 连接/PRAGMA 每次执行，建表迁移每进程每库只做一次（见 _open_and_migrate）
        _open_and_migrate(self, self.db_path, self._init_db_schema)

    def _init_db_schema(self, cursor):
        # shows
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS shows (
            tmdb_id INTEGER PRIMARY KEY,
            name TEXT,
            year TEXT,
            status TEXT,
            poster_local_path TEXT,
            latest_season_number INTEGER,
            last_refreshed_at INTEGER,
            bound_task_names TEXT,
            content_type TEXT
        )
        ''')
        
        # 检查 shows 表的新增字段（兼容旧版本）
        cursor.execute("PRAGMA table_info(shows)")
        columns = [column[1] for column in cursor.fetchall()]
        # 内容类型
        if 'content_type' not in columns:
            cursor.execute('ALTER TABLE shows ADD COLUMN content_type TEXT')
            columns.append('content_type')
        # 自定义海报标记
        if 'is_custom_poster' not in columns:
            cursor.execute('ALTER TABLE shows ADD COLUMN is_custom_poster INTEGER DEFAULT 0')
            columns.append('is_custom_poster')
        # 本地播出时间（Trakt + 时区转换后的节目级播出时间，格式 HH:MM）
        if 'local_air_time' not in columns:
            cursor.execute('ALTER TABLE shows ADD COLUMN local_air_time TEXT')
            columns.append('local_air_time')
        # 节目级原始播出时间（Trakt airs.time，源时区下的 HH:MM）
        if 'air_time_source' not in columns:
            cursor.execute('ALTER TABLE shows ADD COLUMN air_time_source TEXT')
            columns.append('air_time_source')
        # 节目级播出地时区（Trakt airs.timezone，例如 America/New_York）
        if 'air_timezone' not in columns:
            cursor.execute('ALTER TABLE shows ADD COLUMN air_timezone TEXT')
            columns.append('air_timezone')
        # 日期偏移（air_date 转换为 air_date_local 时的日期偏移天数，+1表示延后一天，-1表示提前一天，0表示无偏移）
        if 'air_date_offset' not in columns:
            cursor.execute('ALTER TABLE shows ADD COLUMN air_date_offset INTEGER DEFAULT 0')
            columns.append('air_date_offset')
        # 标记 air_date_offset 是否由用户手动设置（通过 WebUI 编辑元数据页面）
        if 'air_date_offset_manually_set' not in columns:
            cursor.execute('ALTER TABLE shows ADD COLUMN air_date_offset_manually_set INTEGER DEFAULT 0')
            columns.append('air_date_offset_manually_set')

        # seasons
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS seasons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tmdb_id INTEGER,
            season_number INTEGER,
            season_name TEXT,
            episode_count INTEGER,
            refresh_url TEXT,
            UNIQUE (tmdb_id, season_number)
        )
        ''')

        # episodes
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS episodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tmdb_id INTEGER,
            season_number INTEGER,
            episode_number INTEGER,
            name TEXT,
            overview TEXT,
            air_date TEXT,
            runtime INTEGER,
            type TEXT,
            updated_at INTEGER,
            UNIQUE (tmdb_id, season_number, episode_number)
        )
        ''')
        # 迁移：为 episodes 表新增 Trakt 播出时间相关字段（兼容旧版本）
        try:
            cursor.execute('PRAGMA table_info(episodes)')
            ep_columns = [column[1] for column in cursor.fetchall()]
            if 'air_datetime_utc' not in ep_columns:
                cursor.execute('ALTER TABLE episodes ADD COLUMN air_datetime_utc TEXT')
                ep_columns.append('air_datetime_utc')
            if 'air_datetime_local' not in ep_columns:
                cursor.execute('ALTER TABLE episodes ADD COLUMN air_datetime_local TEXT')
                ep_columns.append('air_datetime_local')
            if 'air_date_local' not in ep_columns:
                cursor.execute('ALTER TABLE episodes ADD COLUMN air_date_local TEXT')
        except Exception:
            # 迁移失败不影响主流程，后续逻辑会根据列是否存在做兼容处理
            pass

        # season_metrics（缓存：每季的三项计数）
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS season_metrics (
            tmdb_id INTEGER,
            season_number INTEGER,
            transferred_count INTEGER,
            aired_count INTEGER,
            total_count INTEGER,
            progress_pct INTEGER,
            updated_at INTEGER,
            PRIMARY KEY (tmdb_id, season_number)
        )
        ''')
        # 迁移：如缺少 progress_pct 列则新增
        try:
            cursor.execute('PRAGMA table_info(season_metrics)')
            cols = [c[1] for c in cursor.fetchall()]
            if 'progress_pct' not in cols:
                cursor.execute('ALTER TABLE season_metrics ADD COLUMN progress_pct INTEGER')
        except Exception:
            pass

        # task_metrics（缓存：按任务名 + 保存路径隔离转存进度）
        # 旧版本只有 task_name 主键，同名多季任务会互相覆盖。SQLite 不能直接修改主键，
        # 因此将旧表迁移到复合主键表；旧数据保留为 save_path=''，待下一次任务运行时按路径重算。
        try:
            cursor.execute('PRAGMA table_info(task_metrics)')
            task_metric_columns = cursor.fetchall()
        except Exception:
            task_metric_columns = []

        has_save_path = any(row[1] == 'save_path' for row in task_metric_columns)
        has_composite_pk = (
            any(row[1] == 'task_name' and row[5] == 1 for row in task_metric_columns)
            and any(row[1] == 'save_path' and row[5] == 2 for row in task_metric_columns)
        )
        if task_metric_columns and (not has_save_path or not has_composite_pk):
            cursor.execute('ALTER TABLE task_metrics RENAME TO task_metrics_legacy')
            cursor.execute('''
            CREATE TABLE task_metrics (
                task_name TEXT NOT NULL,
                save_path TEXT NOT NULL DEFAULT '',
                tmdb_id INTEGER,
                season_number INTEGER,
                transferred_count INTEGER,
                progress_pct INTEGER,
                updated_at INTEGER,
                PRIMARY KEY (task_name, save_path)
            )
            ''')
            legacy_columns = {row[1] for row in task_metric_columns}
            progress_expr = 'progress_pct' if 'progress_pct' in legacy_columns else 'NULL'
            save_path_expr = 'save_path' if 'save_path' in legacy_columns else "''"
            cursor.execute(f'''
                INSERT OR IGNORE INTO task_metrics
                    (task_name, save_path, tmdb_id, season_number, transferred_count, progress_pct, updated_at)
                SELECT task_name, COALESCE({save_path_expr}, ''), tmdb_id, season_number, transferred_count, {progress_expr}, updated_at
                FROM task_metrics_legacy
            ''')
            cursor.execute('DROP TABLE task_metrics_legacy')
        else:
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS task_metrics (
                task_name TEXT NOT NULL,
                save_path TEXT NOT NULL DEFAULT '',
                tmdb_id INTEGER,
                season_number INTEGER,
                transferred_count INTEGER,
                progress_pct INTEGER,
                updated_at INTEGER,
                PRIMARY KEY (task_name, save_path)
            )
            ''')

        # task_display_cache（任务列表稳定展示快照）
        # 终态电影/已完结/本季终任务不需要在每次任务列表请求时重复逐集计算。
        # 使用任务名 + 保存路径作为自然键，避免同名多季任务共享快照。
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS task_display_cache (
            task_name TEXT NOT NULL,
            save_path TEXT NOT NULL DEFAULT '',
            tmdb_id INTEGER,
            season_number INTEGER,
            content_type TEXT,
            matched_show_name TEXT,
            matched_year TEXT,
            latest_season_name TEXT,
            matched_status TEXT,
            total_count INTEGER,
            aired_count INTEGER,
            is_terminal INTEGER NOT NULL DEFAULT 0,
            terminal_reason TEXT,
            source_version TEXT,
            finalized_at INTEGER,
            updated_at INTEGER,
            PRIMARY KEY (task_name, save_path)
        )
        ''')
        # 任务列表快照的扩展字段（兼容已有数据库）
        try:
            cursor.execute('PRAGMA table_info(task_display_cache)')
            display_cache_columns = [column[1] for column in cursor.fetchall()]
            for column_name, column_type in (
                ('status_source', 'TEXT'),
                ('is_count_provisional', 'INTEGER NOT NULL DEFAULT 0'),
                ('refresh_enabled', 'INTEGER NOT NULL DEFAULT 1'),
            ):
                if column_name not in display_cache_columns:
                    cursor.execute(f'ALTER TABLE task_display_cache ADD COLUMN {column_name} {column_type}')
        except Exception:
            pass

        # task_status_override（任务级手动终结状态）
        # 一个任务只对应一个季；手动“已完结”只影响当前任务，不影响同一节目的新季任务。
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS task_status_override (
            task_name TEXT NOT NULL,
            save_path TEXT NOT NULL DEFAULT '',
            tmdb_id INTEGER,
            season_number INTEGER,
            status_override TEXT NOT NULL DEFAULT 'ended',
            note TEXT,
            updated_at INTEGER,
            PRIMARY KEY (task_name, save_path)
        )
        ''')

        # emby_items（Emby 媒体库本地缓存，用于影视发现入库状态匹配）
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS emby_items (
            emby_id TEXT PRIMARY KEY,
            name TEXT,
            original_title TEXT,
            year TEXT,
            item_type TEXT,
            provider_tmdb TEXT,
            provider_imdb TEXT,
            provider_tvdb TEXT,
            season_numbers TEXT,
            season_imdb_ids TEXT,
            last_updated INTEGER
        )
        ''')
        # 季级 IMDb：Emby 的 Season 没有 Imdb，只有集上有；豆瓣多季条目填的正是
        # 「该季第一集」的 IMDb。这里存反查结果：{季号: imdb_id}，形如 "2:tt7787482"
        cursor.execute("PRAGMA table_info(emby_items)")
        if 'season_imdb_ids' not in [column[1] for column in cursor.fetchall()]:
            cursor.execute('ALTER TABLE emby_items ADD COLUMN season_imdb_ids TEXT')

        # IMDb 反查缓存（AnyProviderIdEquals 的结果，避免每次刷新重复请求 Emby）
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS emby_imdb_lookup (
            imdb_id TEXT PRIMARY KEY,
            emby_id TEXT,
            item_type TEXT,
            series_emby_id TEXT,
            season_number INTEGER,
            last_updated INTEGER
        )
        ''')

        # feiniu_items（飞牛影视媒体库本地缓存，用于影视发现入库状态匹配）
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS feiniu_items (
            feiniu_id TEXT PRIMARY KEY,
            name TEXT,
            original_title TEXT,
            year TEXT,
            item_type TEXT,
            provider_tmdb TEXT,
            provider_imdb TEXT,
            provider_tvdb TEXT,
            season_numbers TEXT,
            season_checked_at INTEGER DEFAULT 0,
            last_updated INTEGER
        )
        ''')

        # 豆瓣条目 IMDb 缓存（影视发现页按豆瓣 subject id 查 IMDb ID，用于入库比对）
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS douban_imdb_cache (
            subject_id TEXT PRIMARY KEY,
            title TEXT,
            year TEXT,
            imdb_id TEXT,
            is_tv INTEGER DEFAULT 0,
            status TEXT,
            last_updated INTEGER
        )
        ''')
        cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_douban_imdb_cache_imdb
        ON douban_imdb_cache (imdb_id)
        ''')

        # 运行期任务错误登记：同一任务（同名 + 同保存路径）只保留最后一条，
        # 不累计失败次数——总览「有 N 个任务需要你处理」统计的是出错任务数。
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS task_errors (
            task_name TEXT NOT NULL,
            save_path TEXT NOT NULL DEFAULT '',
            message TEXT,
            source TEXT,
            occurred_at INTEGER,
            PRIMARY KEY (task_name, save_path)
        )
        ''')

        # 日历任务级元数据（例如上次全量 TMDB 刷新时间）
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS calendar_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        ''')
    def close(self):
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass

    # shows
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_show(self, tmdb_id:int, name:str, year:str, status:str, poster_local_path:str, latest_season_number:int, last_refreshed_at:int=0, bound_task_names:str="", content_type:str="", is_custom_poster:int=0):
        cursor = self.conn.cursor()
        cursor.execute('''
        INSERT INTO shows (tmdb_id, name, year, status, poster_local_path, latest_season_number, last_refreshed_at, bound_task_names, content_type, is_custom_poster)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tmdb_id) DO UPDATE SET
            name=excluded.name,
            year=excluded.year,
            status=excluded.status,
            poster_local_path=excluded.poster_local_path,
            latest_season_number=excluded.latest_season_number,
            last_refreshed_at=excluded.last_refreshed_at,
            bound_task_names=excluded.bound_task_names,
            content_type=excluded.content_type,
            is_custom_poster=excluded.is_custom_poster
        ''', (tmdb_id, name, year, status, poster_local_path, latest_season_number, last_refreshed_at, bound_task_names, content_type, is_custom_poster))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def touch_show_refreshed_at(self, tmdb_id:int, last_refreshed_at:int):
        cursor = self.conn.cursor()
        cursor.execute(
            'UPDATE shows SET last_refreshed_at=? WHERE tmdb_id=?',
            (int(last_refreshed_at), int(tmdb_id))
        )
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_meta(self, key:str, default=None):
        cursor = self.conn.cursor()
        cursor.execute('SELECT value FROM calendar_meta WHERE key=?', (key,))
        row = cursor.fetchone()
        if not row:
            return default
        return row[0]

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def set_meta(self, key:str, value):
        cursor = self.conn.cursor()
        stored = '' if value is None else str(value)
        cursor.execute(
            '''INSERT INTO calendar_meta (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
            (key, stored)
        )
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def bind_task_to_show(self, tmdb_id:int, task_name:str):
        """绑定任务到节目，在 bound_task_names 字段中记录任务名"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT bound_task_names FROM shows WHERE tmdb_id=?', (tmdb_id,))
        row = cursor.fetchone()
        if not row:
            return False
        
        current_bound_tasks = row[0] or ""
        task_list = current_bound_tasks.split(',') if current_bound_tasks else []
        
        # 如果任务名不在绑定列表中，则添加
        if task_name not in task_list:
            task_list.append(task_name)
            new_bound_tasks = ','.join(task_list)
            cursor.execute('UPDATE shows SET bound_task_names=? WHERE tmdb_id=?', (new_bound_tasks, tmdb_id))
            self.conn.commit()
            return True
        return False

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def unbind_task_from_show(self, tmdb_id:int, task_name:str):
        """从节目解绑任务，更新 bound_task_names 列表"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT bound_task_names FROM shows WHERE tmdb_id=?', (tmdb_id,))
        row = cursor.fetchone()
        if not row:
            return False
        current_bound_tasks = row[0] or ""
        task_list = [t for t in (current_bound_tasks.split(',') if current_bound_tasks else []) if t]
        if task_name in task_list:
            task_list.remove(task_name)
            new_bound_tasks = ','.join(task_list)
            cursor.execute('UPDATE shows SET bound_task_names=? WHERE tmdb_id=?', (new_bound_tasks, tmdb_id))
            self.conn.commit()
            return True
        return False

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_bound_tasks_for_show(self, tmdb_id:int):
        """获取绑定到指定节目的任务列表"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT bound_task_names FROM shows WHERE tmdb_id=?', (tmdb_id,))
        row = cursor.fetchone()
        if not row or not row[0]:
            return []
        return row[0].split(',')

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_show_by_task_name(self, task_name:str):
        """按任务名精确查找绑定的节目。

        bound_task_names 是逗号分隔的任务名。必须整段相等，
        避免「书虫侦探」命中「书虫侦探 第二季」。
        """
        name = (task_name or '').strip()
        if not name:
            return None
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT * FROM shows WHERE bound_task_names IS NOT NULL AND bound_task_names != ''"
        )
        columns = [c[0] for c in cursor.description]
        for row in cursor.fetchall() or []:
            show = dict(zip(columns, row))
            bound = [
                part.strip()
                for part in str(show.get('bound_task_names') or '').split(',')
                if part.strip()
            ]
            if name in bound:
                return show
        return None

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_show(self, tmdb_id:int):
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM shows WHERE tmdb_id=?', (tmdb_id,))
        row = cursor.fetchone()
        if not row:
            return None
        columns = [c[0] for c in cursor.description]
        return dict(zip(columns, row))

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_show(self, tmdb_id:int):
        cursor = self.conn.cursor()
        cursor.execute('DELETE FROM episodes WHERE tmdb_id=?', (tmdb_id,))
        cursor.execute('DELETE FROM seasons WHERE tmdb_id=?', (tmdb_id,))
        cursor.execute('DELETE FROM shows WHERE tmdb_id=?', (tmdb_id,))
        self.conn.commit()

    # seasons
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_season(self, tmdb_id:int, season_number:int, episode_count:int, refresh_url:str, season_name:str=""):
        cursor = self.conn.cursor()
        # 迁移：如缺少 season_name 字段则补充
        try:
            cursor.execute("PRAGMA table_info(seasons)")
            columns = [column[1] for column in cursor.fetchall()]
            if 'season_name' not in columns:
                cursor.execute('ALTER TABLE seasons ADD COLUMN season_name TEXT')
        except Exception:
            pass
        cursor.execute('''
        INSERT INTO seasons (tmdb_id, season_number, season_name, episode_count, refresh_url)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(tmdb_id, season_number) DO UPDATE SET
            season_name=excluded.season_name,
            episode_count=excluded.episode_count,
            refresh_url=excluded.refresh_url
        ''', (tmdb_id, season_number, season_name, episode_count, refresh_url))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_season(self, tmdb_id:int, season_number:int):
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM seasons WHERE tmdb_id=? AND season_number=?', (tmdb_id, season_number))
        row = cursor.fetchone()
        if not row:
            return None
        columns = [c[0] for c in cursor.description]
        return dict(zip(columns, row))

    # episodes
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_episode(self, tmdb_id:int, season_number:int, episode_number:int, name:str, overview:str, air_date:str, runtime, ep_type:str, updated_at:int):
        cursor = self.conn.cursor()
        cursor.execute('''
        INSERT INTO episodes (tmdb_id, season_number, episode_number, name, overview, air_date, runtime, type, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tmdb_id, season_number, episode_number) DO UPDATE SET
            name=excluded.name,
            overview=excluded.overview,
            air_date=excluded.air_date,
            runtime=COALESCE(episodes.runtime, excluded.runtime),
            type=COALESCE(excluded.type, episodes.type),
            updated_at=excluded.updated_at
        ''', (tmdb_id, season_number, episode_number, name, overview, air_date, runtime, ep_type, updated_at))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def update_episode_air_date_local(self, tmdb_id: int, season_number: int, episode_number: int, air_date_local: str):
        """更新单集的本地播出日期"""
        cursor = self.conn.cursor()
        cursor.execute('''
        UPDATE episodes
        SET air_date_local = ?
        WHERE tmdb_id = ? AND season_number = ? AND episode_number = ?
        ''', (air_date_local, tmdb_id, season_number, episode_number))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def list_latest_season_episodes(self, tmdb_id:int, latest_season:int):
        cursor = self.conn.cursor()
        cursor.execute('''
        SELECT episode_number, name, overview, air_date, runtime, type, air_date_local
        FROM episodes
        WHERE tmdb_id=? AND season_number=?
        ORDER BY episode_number ASC
        ''', (tmdb_id, latest_season))
        rows = cursor.fetchall()
        return [
            {
                'episode_number': r[0],
                'name': r[1],
                'overview': r[2],
                'air_date': r[3],
                'runtime': r[4],
                'type': r[5],
                'air_date_local': r[6] if len(r) > 6 else None,
            } for r in rows
        ]

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def list_all_latest_episodes(self):
        """返回所有已知剧目的最新季的所有集（扁平列表，供前端汇总显示）"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT tmdb_id, name, year, status, poster_local_path, latest_season_number FROM shows')
        shows = cursor.fetchall()
        result = []
        for tmdb_id, name, year, status, poster_local_path, latest_season in shows:
            eps = self.list_latest_season_episodes(tmdb_id, latest_season)
            for e in eps:
                item = {
                    'tmdb_id': tmdb_id,
                    'show_name': name,
                    'year': year,
                    'status': status,
                    'poster_local_path': poster_local_path,
                    'season_number': latest_season,
                    **e,
                }
                result.append(item)
        return result

    # --------- 孤儿数据清理（seasons / episodes / season_metrics / task_metrics / task_display_cache / shows） ---------
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def cleanup_orphan_data(self, valid_task_pairs, valid_task_names, keep_tmdb_ids=None):
        """清理不再与任何任务对应的数据

        参数:
            valid_task_pairs: 由当前任务映射得到的 (tmdb_id, season_number) 元组列表
            valid_task_names: 当前存在的任务名列表
            keep_tmdb_ids: 仍被任何任务匹配（match.tmdb_id）的剧集 id 集合。
                这些剧集的全部季数据保留——异步匹配未完成/未声明季号的任务还引用着它们，
                按 pairs 清理会误删刚建任务对应季的集数数据（任务列表显示 0/0）。

        规则:
        - task_metrics/task_display_cache/task_status_override: 删除 task_name 不在当前任务列表中的记录
        - transfer_records: 删除 task_name 不在当前任务列表中的转存记录（历史版本删除任务时不清理，
          会把旧进度串给同名/同路径的新任务；rename/undo_rename 是重命名操作日志，保留）
        - seasons/episodes/season_metrics: 仅保留出现在 valid_task_pairs 内的记录；其余删除
          （keep_tmdb_ids 内剧集的全部季保留）
        - shows: 仅保留出现在 valid_task_pairs 或 keep_tmdb_ids 内的 tmdb_id；其余删除
        - shows.bound_task_names: 剔除已删除任务的名字（旧绑定会把同名新任务的匹配改回旧节目）
        """
        try:
            cursor = self.conn.cursor()
            keep_ids = set()
            for tid in (keep_tmdb_ids or []):
                try:
                    keep_ids.add(int(tid))
                except (TypeError, ValueError):
                    continue

            # 1) 清理 task_metrics（孤立任务）
            try:
                if not valid_task_names:
                    cursor.execute('DELETE FROM task_metrics')
                    cursor.execute('DELETE FROM task_display_cache')
                    cursor.execute('DELETE FROM task_status_override')
                    cursor.execute('DELETE FROM task_errors')
                else:
                    placeholders = ','.join(['?'] * len(valid_task_names))
                    cursor.execute(f"DELETE FROM task_metrics WHERE task_name NOT IN ({placeholders})", valid_task_names)
                    cursor.execute(f"DELETE FROM task_display_cache WHERE task_name NOT IN ({placeholders})", valid_task_names)
                    cursor.execute(f"DELETE FROM task_status_override WHERE task_name NOT IN ({placeholders})", valid_task_names)
                    cursor.execute(f"DELETE FROM task_errors WHERE task_name NOT IN ({placeholders})", valid_task_names)
            except Exception:
                pass

            # 1b) 清理孤立转存记录：任务已删除时其记录一并移除（与删除任务同口径），
            # 避免同名/同路径的新任务继承旧记录导致进度串数据。
            # rename/undo_rename 是重命名操作日志，不属于任何任务，保留。
            try:
                if valid_task_names:
                    placeholders = ','.join(['?'] * len(valid_task_names))
                    cursor.execute(
                        f"DELETE FROM transfer_records WHERE task_name NOT IN ({placeholders}, 'rename', 'undo_rename')",
                        list(valid_task_names)
                    )
                else:
                    cursor.execute("DELETE FROM transfer_records WHERE task_name NOT IN ('rename', 'undo_rename')")
            except Exception:
                pass

            # 2) 清理 seasons/episodes 与 season_metrics（仅保留任务声明的 (tmdb_id, season)；
            #    keep_ids 内剧集的全部季保留，防止误删异步匹配尚未声明季号的任务的数据）
            # 组装参数列表
            pairs = [(int(tid), int(sn)) for (tid, sn) in (valid_task_pairs or []) if tid and sn]
            keep_clause = ''
            keep_params = []
            if keep_ids:
                keep_placeholders = ','.join(['?'] * len(keep_ids))
                keep_clause = f' AND tmdb_id NOT IN ({keep_placeholders})'
                keep_params = list(keep_ids)

            if not pairs:
                # 没有任何有效任务映射：清空未被保留剧集的 seasons/episodes/season_metrics
                try:
                    if not keep_ids:
                        cursor.execute('DELETE FROM episodes')
                        cursor.execute('DELETE FROM seasons')
                        cursor.execute('DELETE FROM season_metrics')
                    else:
                        for table in ('episodes', 'seasons', 'season_metrics'):
                            cursor.execute(f'DELETE FROM {table}{keep_clause}', keep_params)
                except Exception:
                    pass
            else:
                # 批量删除不在 pairs 中的记录
                # 为 (tmdb_id, season_number) 对构造占位符
                tuple_placeholders = ','.join(['(?, ?)'] * len(pairs))
                flat_params = []
                for tid, sn in pairs:
                    flat_params.extend([tid, sn])

                # episodes 先删（避免残留）
                try:
                    cursor.execute(
                        f'''DELETE FROM episodes
                            WHERE (tmdb_id, season_number) NOT IN ({tuple_placeholders}){keep_clause}''',
                        flat_params + keep_params
                    )
                except Exception:
                    pass

                # seasons 再删
                try:
                    cursor.execute(
                        f'''DELETE FROM seasons
                            WHERE (tmdb_id, season_number) NOT IN ({tuple_placeholders}){keep_clause}''',
                        flat_params + keep_params
                    )
                except Exception:
                    pass

                # season_metrics 最后删
                try:
                    cursor.execute(
                        f'''DELETE FROM season_metrics
                            WHERE (tmdb_id, season_number) NOT IN ({tuple_placeholders}){keep_clause}''',
                        flat_params + keep_params
                    )
                except Exception:
                    pass

            # 3) 清理孤立的 shows（仅保留出现在 valid_task_pairs / keep_tmdb_ids 中的 tmdb_id）
            # 从 valid_task_pairs 中提取所有有效的 tmdb_id
            valid_tmdb_ids = set()
            for tid, sn in pairs:
                if tid:
                    valid_tmdb_ids.add(int(tid))
            valid_tmdb_ids |= keep_ids

            if not valid_tmdb_ids:
                # 没有任何有效的 tmdb_id：清空所有 shows
                # 注意：episodes 和 seasons 已经在步骤 2 中被清理了
                try:
                    cursor.execute('DELETE FROM shows')
                except Exception:
                    pass
            else:
                # 删除不在有效 tmdb_id 列表中的 shows
                # 注意：对应的 episodes 和 seasons 在步骤 2 中应该已经被清理了
                # 但为了确保没有残留数据，我们再次清理可能残留的孤立数据
                try:
                    placeholders = ','.join(['?'] * len(valid_tmdb_ids))
                    # 先清理可能残留的孤立 episodes、seasons 和 season_metrics（针对被删除的 shows）
                    cursor.execute(
                        f'DELETE FROM episodes WHERE tmdb_id NOT IN ({placeholders})',
                        list(valid_tmdb_ids)
                    )
                    cursor.execute(
                        f'DELETE FROM seasons WHERE tmdb_id NOT IN ({placeholders})',
                        list(valid_tmdb_ids)
                    )
                    cursor.execute(
                        f'DELETE FROM season_metrics WHERE tmdb_id NOT IN ({placeholders})',
                        list(valid_tmdb_ids)
                    )
                    # 最后删除孤立的 shows
                    cursor.execute(
                        f'DELETE FROM shows WHERE tmdb_id NOT IN ({placeholders})',
                        list(valid_tmdb_ids)
                    )
                except Exception:
                    pass

            # 4) 清理存活节目 bound_task_names 里已删除任务的名字：
            #    旧绑定会让同名新任务在双向同步时被改回旧节目的 tmdb 匹配
            try:
                valid_name_set = {str(n) for n in (valid_task_names or [])}
                cursor.execute('SELECT tmdb_id, bound_task_names FROM shows')
                for show_id, bound in (cursor.fetchall() or []):
                    if not bound:
                        continue
                    names = [n.strip() for n in str(bound).split(',') if n and n.strip()]
                    kept = [n for n in names if n in valid_name_set]
                    if kept != names:
                        cursor.execute(
                            'UPDATE shows SET bound_task_names = ? WHERE tmdb_id = ?',
                            (','.join(kept), show_id)
                        )
            except Exception:
                pass

            self.conn.commit()
            return True
        except Exception:
            # 静默失败，避免影响核心流程
            return False

    # 任务级状态清理（删除任务 / 重置文件夹时调用）
    _TASK_STATE_TABLES = ('task_metrics', 'task_display_cache', 'task_status_override', 'task_errors')

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_task_error(self, task_name, message, save_path='', source='runner', occurred_at=None):
        """登记任务最近一次错误（同名 + 同路径只保留一行，不累计次数）。

        重复失败只刷新错误文案与时间，不会产生多行，因此总览统计的是
        「多少个任务出错」而不是「出错多少次」。
        """
        name = str(task_name or '').strip()
        if not name:
            return False
        path = normalize_save_path(save_path)
        now_ts = int(time.time()) if occurred_at is None else int(occurred_at)
        cursor = self.conn.cursor()
        try:
            cursor.execute(
                '''
                INSERT INTO task_errors (task_name, save_path, message, source, occurred_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(task_name, save_path) DO UPDATE SET
                    message=excluded.message,
                    source=excluded.source,
                    occurred_at=excluded.occurred_at
                ''',
                (name, path, str(message or '').strip(), str(source or '').strip(), now_ts),
            )
            self.conn.commit()
            return True
        except Exception:
            return False

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def clear_task_error(self, task_name, save_path=None):
        """清除任务错误登记；save_path=None 清同名全部，传路径只清精确行。"""
        name = str(task_name or '').strip()
        if not name:
            return 0
        cursor = self.conn.cursor()
        try:
            if save_path is None:
                cursor.execute('DELETE FROM task_errors WHERE task_name = ?', (name,))
            else:
                cursor.execute(
                    'DELETE FROM task_errors WHERE task_name = ? AND save_path = ?',
                    (name, normalize_save_path(save_path)),
                )
            self.conn.commit()
            return int(cursor.rowcount or 0)
        except Exception:
            return 0

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_errors(self):
        """读取全部任务错误登记，每个出错任务最多一行。"""
        cursor = self.conn.cursor()
        try:
            cursor.execute(
                'SELECT task_name, save_path, message, source, occurred_at '
                'FROM task_errors ORDER BY occurred_at DESC'
            )
            return [
                {
                    'taskname': row[0],
                    'task_name': row[0],
                    'save_path': row[1] or '',
                    'message': row[2] or '',
                    'source': row[3] or '',
                    'occurred_at': row[4],
                }
                for row in (cursor.fetchall() or [])
                if row and row[0]
            ]
        except Exception:
            return []

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_task_state(self, task_name, save_path=None):
        """删除任务级状态行（task_metrics / task_display_cache / task_status_override）。

        save_path 为空时按任务名删除全部行（任务已不存在时的兜底，含旧版本空路径行）；
        传入路径时仅删除 (task_name, save_path) 精确行，保护同名多季兄弟任务。
        返回删除的行数。
        """
        name = str(task_name or '').strip()
        if not name:
            return 0
        cursor = self.conn.cursor()
        deleted = 0
        try:
            if save_path is None or str(save_path).strip() == '':
                for table in self._TASK_STATE_TABLES:
                    cursor.execute(f'DELETE FROM {table} WHERE task_name = ?', (name,))
                    deleted += int(cursor.rowcount or 0)
            else:
                path = normalize_save_path(save_path)
                for table in self._TASK_STATE_TABLES:
                    cursor.execute(
                        f'DELETE FROM {table} WHERE task_name = ? AND save_path = ?',
                        (name, path)
                    )
                    deleted += int(cursor.rowcount or 0)
            self.conn.commit()
            return deleted
        except Exception:
            return deleted

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_task_state_by_path(self, save_path):
        """按保存路径删除任务级状态行（重置文件夹时进度归零）。"""
        path = normalize_save_path(save_path)
        if not path:
            return 0
        cursor = self.conn.cursor()
        deleted = 0
        try:
            for table in self._TASK_STATE_TABLES:
                cursor.execute(f'DELETE FROM {table} WHERE save_path = ?', (path,))
                deleted += int(cursor.rowcount or 0)
            self.conn.commit()
            return deleted
        except Exception:
            return deleted

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def cleanup_orphan_task_paths(self, valid_name_path_pairs):
        """按 (任务名, 保存路径) 精确清理换路径/删多季任务留下的旧行。

        同名任务的另一季（或改过保存路径的旧任务）删除后，其 (name, path) 行
        不会被按名清理识别（任务名仍被存活任务使用）。这里按当前任务的精确
        (name, path) 集合兜底：状态表按精确键删；转存记录优先匹配任务原路径，
        缺少归属信息的旧记录按实际目录判断。
        rename/undo_rename 是重命名操作日志，保留。返回删除行数。
        """
        try:
            valid_pairs = set()
            valid_paths_by_name = {}
            for name, path in (valid_name_path_pairs or []):
                name = str(name or '').strip()
                if not name:
                    continue
                path = normalize_save_path(path)
                valid_pairs.add((name, path))
                valid_paths_by_name.setdefault(name, []).append(path)
            if not valid_pairs:
                return 0
            cursor = self.conn.cursor()
            deleted = 0

            # 状态表：精确 (name, path) 键
            for table in self._TASK_STATE_TABLES:
                try:
                    cursor.execute(f'SELECT task_name, save_path FROM {table}')
                    for row_name, row_path in (cursor.fetchall() or []):
                        key = (str(row_name or '').strip(), normalize_save_path(row_path))
                        if key in valid_pairs:
                            continue
                        cursor.execute(
                            f'DELETE FROM {table} WHERE task_name = ? AND save_path = ?',
                            (key[0], key[1])
                        )
                        deleted += int(cursor.rowcount or 0)
                except Exception:
                    continue

            # 启动时可能尚未实例化 RecordDB，兼容还未迁移的旧表。
            try:
                columns = {column[1] for column in cursor.execute('PRAGMA table_info(transfer_records)')}
                record_column = 'save_path' if 'save_path' in columns else 'NULL'
                owner_column = 'task_save_path' if 'task_save_path' in columns else 'NULL'
                cursor.execute(
                    f'SELECT id, task_name, {record_column}, {owner_column} FROM transfer_records '
                    "WHERE task_name NOT IN ('rename', 'undo_rename')"
                )
                for record_id, task_name, record_path, owner_path in cursor.fetchall():
                    name = str(task_name or '').strip()
                    # 无路径的旧记录只要仍有一个可能归属的同名任务就保留。
                    if any(record_belongs_to_task_path(record_path, owner_path, task_path)
                           for task_path in valid_paths_by_name.get(name, [])):
                        continue
                    cursor.execute('DELETE FROM transfer_records WHERE id = ?', (record_id,))
                    deleted += int(cursor.rowcount or 0)
            except Exception:
                pass

            self.conn.commit()
            return deleted
        except Exception:
            return 0

    # 内容类型管理方法
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def update_show_content_type(self, tmdb_id:int, content_type:str):
        """更新节目的内容类型"""
        cursor = self.conn.cursor()
        cursor.execute('UPDATE shows SET content_type=? WHERE tmdb_id=?', (content_type, tmdb_id))
        self.conn.commit()
        return cursor.rowcount > 0

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_show_content_type(self, tmdb_id:int):
        """获取节目的内容类型"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT content_type FROM shows WHERE tmdb_id=?', (tmdb_id,))
        row = cursor.fetchone()
        return row[0] if row else None

    # 节目本地播出时间管理（基于 Trakt 节目级 aired_time + 时区转换）
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def update_show_local_air_time(self, tmdb_id: int, local_air_time: str):
        """
        更新节目在本地时区的统一播出时间（格式：HH:MM）。
        若传入空字符串或 None，则清空该字段，回退到全局播出集数刷新时间。
        """
        cursor = self.conn.cursor()
        value = (local_air_time or '').strip()
        cursor.execute('UPDATE shows SET local_air_time=? WHERE tmdb_id=?', (value, tmdb_id))
        self.conn.commit()
        return cursor.rowcount > 0

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_show_local_air_time(self, tmdb_id: int):
        """获取节目在本地时区的统一播出时间（HH:MM），无则返回 None。"""
        cursor = self.conn.cursor()
        try:
            cursor.execute('SELECT local_air_time FROM shows WHERE tmdb_id=?', (tmdb_id,))
        except Exception:
            # 旧版本可能没有该字段，直接返回 None
            return None
        row = cursor.fetchone()
        if not row:
            return None
        value = row[0]
        if value is None:
            return None
        value = str(value).strip()
        return value or None

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def update_show_air_schedule(self, tmdb_id: int, local_air_time=None, air_time_source=None, air_timezone=None, air_date_offset=None, air_date_offset_manually_set=None):
        """
        批量更新节目的播出时间相关字段：
        - local_air_time: 本地时区统一播出时间（HH:MM）
        - air_time_source: 源时区播出时间（Trakt airs.time，HH:MM）
        - air_timezone: 源时区名称（Trakt airs.timezone，例如 America/New_York）
        - air_date_offset: 日期偏移天数（+1表示延后一天，-1表示提前一天，0表示无偏移）
        - air_date_offset_manually_set: 标记 air_date_offset 是否由用户手动设置（1表示手动设置，0表示自动计算）
        传入 None 表示不更新该字段；传入空字符串表示清空。
        """
        fields = []
        params = []
        if local_air_time is not None:
            fields.append("local_air_time=?")
            params.append((local_air_time or "").strip())
        if air_time_source is not None:
            fields.append("air_time_source=?")
            params.append((air_time_source or "").strip())
        if air_timezone is not None:
            fields.append("air_timezone=?")
            params.append((air_timezone or "").strip())
        if air_date_offset is not None:
            fields.append("air_date_offset=?")
            params.append(int(air_date_offset) if air_date_offset is not None else 0)
        if air_date_offset_manually_set is not None:
            fields.append("air_date_offset_manually_set=?")
            params.append(1 if air_date_offset_manually_set else 0)
        if not fields:
            return False
        cursor = self.conn.cursor()
        params.append(tmdb_id)
        sql = f'UPDATE shows SET {", ".join(fields)} WHERE tmdb_id=?'
        cursor.execute(sql, params)
        rowcount = cursor.rowcount
        self.conn.commit()
        return rowcount > 0

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_show_air_schedule(self, tmdb_id: int):
        """
        获取节目播出时间相关配置：
        - local_air_time: 本地统一播出时间（HH:MM）
        - air_time_source: 源时区播出时间（HH:MM）
        - air_timezone: 源时区名称
        - air_date_offset: 日期偏移天数（+1表示延后一天，-1表示提前一天，0表示无偏移）
        
        如果发现没有 air_date_offset 但有时区信息，会自动从已有集数据计算并补上偏移值
        """
        cursor = self.conn.cursor()
        try:
            cursor.execute(
                'SELECT local_air_time, air_time_source, air_timezone, air_date_offset, air_date_offset_manually_set FROM shows WHERE tmdb_id=?',
                (tmdb_id,),
            )
        except Exception:
            # 兼容旧版本数据库（可能没有 air_date_offset 或 air_date_offset_manually_set 字段）
            try:
                # 先尝试查询包含 air_date_offset 但不包含 air_date_offset_manually_set 的情况
                try:
                    cursor.execute(
                        'SELECT local_air_time, air_time_source, air_timezone, air_date_offset FROM shows WHERE tmdb_id=?',
                        (tmdb_id,),
                    )
                    row = cursor.fetchone()
                    if not row:
                        return None
                    air_time_source = (row[1] or "").strip() if row[1] is not None else ""
                    air_timezone = (row[2] or "").strip() if row[2] is not None else ""
                    air_date_offset = int(row[3]) if row[3] is not None else 0
                    air_date_offset_manually_set = 0  # 旧数据默认为未手动设置
                    return {
                        "local_air_time": (row[0] or "").strip() if row[0] is not None else "",
                        "air_time_source": air_time_source,
                        "air_timezone": air_timezone,
                        "air_date_offset": air_date_offset,
                        "air_date_offset_manually_set": bool(air_date_offset_manually_set),
                    }
                except Exception:
                    # 如果连 air_date_offset 字段都没有，使用最旧的查询方式
                    cursor.execute(
                        'SELECT local_air_time, air_time_source, air_timezone FROM shows WHERE tmdb_id=?',
                        (tmdb_id,),
                    )
                    row = cursor.fetchone()
                    if not row:
                        return None
                    air_time_source = (row[1] or "").strip() if row[1] is not None else ""
                    air_timezone = (row[2] or "").strip() if row[2] is not None else ""
                    air_date_offset = 0
                    air_date_offset_manually_set = 0
                    return {
                        "local_air_time": (row[0] or "").strip() if row[0] is not None else "",
                        "air_time_source": air_time_source,
                        "air_timezone": air_timezone,
                        "air_date_offset": air_date_offset,
                        "air_date_offset_manually_set": bool(air_date_offset_manually_set),
                    }
            except Exception:
                return None
        row = cursor.fetchone()
        if not row:
            return None
        air_time_source = (row[1] or "").strip() if row[1] is not None else ""
        air_timezone = (row[2] or "").strip() if row[2] is not None else ""
        air_date_offset = int(row[3]) if row[3] is not None else 0
        air_date_offset_manually_set = int(row[4]) if row[4] is not None else 0
        
        # 重要：不要自动计算并覆盖偏移值！
        # 如果用户手动设置了偏移值（即使为0），应该保持原值
        # 只有在确实没有偏移值（NULL）且有时区信息时，才尝试自动计算
        # 但这里我们不再自动计算，因为可能会覆盖用户手动设置的值
        # 如果需要自动计算，应该在初始同步时进行，而不是在读取时
        
        result = {
            "local_air_time": (row[0] or "").strip() if row[0] is not None else "",
            "air_time_source": air_time_source,
            "air_timezone": air_timezone,
            "air_date_offset": air_date_offset,
            "air_date_offset_manually_set": bool(air_date_offset_manually_set),
        }
        return result
    
    def _calculate_date_offset_from_existing_episodes(self, tmdb_id: int) -> int:
        """
        从已有集数据计算日期偏移（用于自动补上旧数据的偏移值）
        """
        try:
            cursor = self.conn.cursor()
            # 获取最新季的前几集，比较 air_date 和 air_date_local
            cursor.execute(
                """
                SELECT e.air_date, e.air_date_local
                FROM episodes e
                INNER JOIN shows s ON e.tmdb_id = s.tmdb_id
                WHERE e.tmdb_id=? AND e.season_number=?
                  AND e.air_date IS NOT NULL AND e.air_date != ''
                  AND e.air_date_local IS NOT NULL AND e.air_date_local != ''
                ORDER BY e.episode_number ASC
                LIMIT 5
                """,
                (int(tmdb_id), self.get_show(int(tmdb_id)).get('latest_season_number') or 1)
            )
            rows = cursor.fetchall()
            
            if not rows:
                return 0
            
            # 计算每集的日期差异，取最常见的偏移值
            offsets = []
            from datetime import datetime as _dt
            for air_date, air_date_local in rows:
                try:
                    date_orig = _dt.strptime(str(air_date), "%Y-%m-%d").date()
                    date_local = _dt.strptime(str(air_date_local), "%Y-%m-%d").date()
                    offset = (date_local - date_orig).days
                    offsets.append(offset)
                except Exception:
                    continue
            
            if not offsets:
                return 0
            
            # 返回最常见的偏移值（如果所有集的偏移都相同，则使用该值）
            if len(set(offsets)) == 1:
                return offsets[0]
            
            # 如果偏移不一致，返回最常见的偏移值
            from collections import Counter
            most_common = Counter(offsets).most_common(1)
            if most_common:
                return most_common[0][0]
            
            return 0
        except Exception:
            return 0

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_shows_by_content_type(self, content_type:str):
        """根据内容类型获取节目列表"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM shows WHERE content_type=? ORDER BY name', (content_type,))
        rows = cursor.fetchall()
        if not rows:
            return []
        columns = [c[0] for c in cursor.description]
        return [dict(zip(columns, row)) for row in rows]

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_all_content_types(self):
        """获取所有已使用的内容类型"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT DISTINCT content_type FROM shows WHERE content_type IS NOT NULL AND content_type != "" ORDER BY content_type')
        rows = cursor.fetchall()
        return [row[0] for row in rows]

    def bind_task_and_content_type(self, tmdb_id:int, task_name:str, content_type:str):
        """绑定任务到节目并设置内容类型"""
        # 先绑定任务
        self.bind_task_to_show(tmdb_id, task_name)
        # 再更新内容类型
        self.update_show_content_type(tmdb_id, content_type)

    # --------- 统计缓存（season_metrics / task_metrics） ---------
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_season_metrics(self, tmdb_id:int, season_number:int, transferred_count, aired_count, total_count, progress_pct, updated_at:int):
        """写入/更新季级指标缓存。允许某些字段传 None，保持原值不变。"""
        cursor = self.conn.cursor()
        cursor.execute('''
        INSERT INTO season_metrics (tmdb_id, season_number, transferred_count, aired_count, total_count, progress_pct, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tmdb_id, season_number) DO UPDATE SET
            transferred_count=COALESCE(excluded.transferred_count, transferred_count),
            aired_count=COALESCE(excluded.aired_count, aired_count),
            total_count=COALESCE(excluded.total_count, total_count),
            progress_pct=COALESCE(excluded.progress_pct, progress_pct),
            updated_at=MAX(COALESCE(excluded.updated_at, 0), COALESCE(updated_at, 0))
        ''', (tmdb_id, season_number, transferred_count, aired_count, total_count, progress_pct, updated_at))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_season_metrics(self, tmdb_id:int, season_number:int):
        cursor = self.conn.cursor()
        cursor.execute('SELECT transferred_count, aired_count, total_count, progress_pct, updated_at FROM season_metrics WHERE tmdb_id=? AND season_number=?', (tmdb_id, season_number))
        row = cursor.fetchone()
        if not row:
            return None
        return {
            'transferred_count': row[0],
            'aired_count': row[1],
            'total_count': row[2],
            'progress_pct': row[3],
            'updated_at': row[4],
        }

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_task_metrics(self, task_name:str, tmdb_id:int, season_number:int, transferred_count:int, progress_pct, updated_at:int, save_path=''):
        save_path = normalize_save_path(save_path)
        cursor = self.conn.cursor()
        cursor.execute('''
        INSERT INTO task_metrics (task_name, save_path, tmdb_id, season_number, transferred_count, progress_pct, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_name, save_path) DO UPDATE SET
            tmdb_id=excluded.tmdb_id,
            season_number=excluded.season_number,
            transferred_count=excluded.transferred_count,
            progress_pct=COALESCE(excluded.progress_pct, progress_pct),
            updated_at=excluded.updated_at
        ''', (task_name, save_path, tmdb_id, season_number, transferred_count, progress_pct, updated_at))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_metrics(self, task_name:str, save_path=''):
        """获取任务的进度指标（直接从数据库读取最新数据）
        
        在 WAL 模式下，即使主数据库文件已经是最新的，新连接建立时的快照可能基于旧的 WAL 索引文件状态，
        导致读取到旧数据。通过执行 PASSIVE checkpoint 来更新 WAL 索引文件（-shm），
        让新连接基于最新状态建立快照，从而确保读取到最新的已提交数据。
        
        这解决了定时任务执行时，即使前后端和主数据库都是最新数据，但定时任务仍读取到旧数据的问题。
        
        PASSIVE checkpoint 模式不会阻塞其他连接，性能影响较小，但能确保读取到最新数据。
        """
        cursor = self.conn.cursor()
        # 在 WAL 模式下，确保读取最新数据
        # 执行 PASSIVE checkpoint 来更新 WAL 索引文件，让新连接基于最新状态建立快照
        # PASSIVE 模式不会阻塞其他连接，性能影响较小，但能确保读取到最新数据
        try:
            # 执行 PASSIVE checkpoint，更新 WAL 索引文件（-shm），标记最新的写入点
            # 这样新连接建立时，会基于最新的 WAL 索引状态建立快照，能读取到最新数据
            cursor.execute('PRAGMA wal_checkpoint(PASSIVE)')
            cursor.fetchone()
        except Exception:
            # 如果 checkpoint 失败（例如数据库被锁定），继续执行主查询
            # 在大多数情况下，即使 checkpoint 失败，读取操作仍能看到已提交的数据
            pass
        
        save_path = normalize_save_path(save_path)
        # 从数据库直接查询最新的任务进度，并带出转存数 / 当前季集数供完成判定。
        # 传入保存路径时只读该路径，不能回退到同名任务的旧无路径缓存。
        cursor.execute(
            'SELECT progress_pct, transferred_count, tmdb_id, season_number FROM task_metrics WHERE task_name=? AND save_path=?',
            (task_name, save_path),
        )
        row = cursor.fetchone()
        if not row:
            return None
        progress_pct, transferred_count, tmdb_id, season_number = row
        total_count = None
        if tmdb_id is not None and season_number is not None:
            try:
                season_metrics = self.get_season_metrics(int(tmdb_id), int(season_number)) or {}
                if season_metrics.get('total_count') not in (None,):
                    total_count = int(season_metrics.get('total_count') or 0)
                if not total_count:
                    cursor.execute(
                        'SELECT episode_count FROM seasons WHERE tmdb_id=? AND season_number=?',
                        (int(tmdb_id), int(season_number)),
                    )
                    season_row = cursor.fetchone()
                    if season_row:
                        total_count = int(season_row[0] or 0)
            except Exception:
                total_count = None
        return {
            'progress_pct': progress_pct,
            'transferred_count': transferred_count,
            'total_count': total_count,
            'tmdb_id': tmdb_id,
            'season_number': season_number,
        }

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_task_display_cache(self, task_name: str, save_path='', **values):
        """写入任务列表稳定展示快照。"""
        name = str(task_name or '').strip()
        if not name:
            return
        path = normalize_save_path(save_path)
        fields = {
            'tmdb_id': values.get('tmdb_id'),
            'season_number': values.get('season_number'),
            'content_type': values.get('content_type') or '',
            'matched_show_name': values.get('matched_show_name') or '',
            'matched_year': values.get('matched_year') or '',
            'latest_season_name': values.get('latest_season_name') or '',
            'matched_status': values.get('matched_status') or '',
            'total_count': values.get('total_count'),
            'aired_count': values.get('aired_count'),
            'is_terminal': 1 if values.get('is_terminal') else 0,
            'terminal_reason': values.get('terminal_reason') or '',
            'status_source': values.get('status_source') or '',
            'is_count_provisional': 1 if values.get('is_count_provisional') else 0,
            'refresh_enabled': 1 if values.get('refresh_enabled', True) else 0,
            'source_version': values.get('source_version') or '',
            'finalized_at': values.get('finalized_at'),
            'updated_at': values.get('updated_at'),
        }
        cursor = self.conn.cursor()
        cursor.execute('''
        INSERT INTO task_display_cache (
            task_name, save_path, tmdb_id, season_number, content_type,
            matched_show_name, matched_year, latest_season_name,
            matched_status, total_count, aired_count, is_terminal,
            terminal_reason, status_source, is_count_provisional, refresh_enabled,
            source_version, finalized_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_name, save_path) DO UPDATE SET
            tmdb_id=excluded.tmdb_id,
            season_number=excluded.season_number,
            content_type=excluded.content_type,
            matched_show_name=excluded.matched_show_name,
            matched_year=excluded.matched_year,
            latest_season_name=excluded.latest_season_name,
            matched_status=excluded.matched_status,
            total_count=excluded.total_count,
            aired_count=excluded.aired_count,
            is_terminal=excluded.is_terminal,
            terminal_reason=excluded.terminal_reason,
            status_source=excluded.status_source,
            is_count_provisional=excluded.is_count_provisional,
            refresh_enabled=excluded.refresh_enabled,
            source_version=excluded.source_version,
            finalized_at=excluded.finalized_at,
            updated_at=excluded.updated_at
        ''', (
            name, path, fields['tmdb_id'], fields['season_number'], fields['content_type'],
            fields['matched_show_name'], fields['matched_year'], fields['latest_season_name'],
            fields['matched_status'], fields['total_count'], fields['aired_count'], fields['is_terminal'],
            fields['terminal_reason'], fields['status_source'], fields['is_count_provisional'], fields['refresh_enabled'],
            fields['source_version'], fields['finalized_at'], fields['updated_at'],
        ))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_display_cache(self, task_name: str, save_path=''):
        """读取任务列表稳定展示快照。"""
        name = str(task_name or '').strip()
        if not name:
            return None
        path = normalize_save_path(save_path)
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT task_name, save_path, tmdb_id, season_number, content_type,
                   matched_show_name, matched_year, latest_season_name,
                   matched_status, total_count, aired_count, is_terminal,
                   terminal_reason, status_source, is_count_provisional, refresh_enabled,
                   source_version, finalized_at, updated_at
            FROM task_display_cache
            WHERE task_name=? AND save_path=?
        ''', (name, path))
        row = cursor.fetchone()
        if not row:
            return None
        columns = [column[0] for column in cursor.description]
        return dict(zip(columns, row))

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_display_cache_map(self):
        """批量读取任务展示快照，避免任务列表逐任务查询。"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM task_display_cache')
        columns = [column[0] for column in cursor.description]
        return {
            (str(row[0] or '').strip(), normalize_save_path(row[1])): dict(zip(columns, row))
            for row in (cursor.fetchall() or [])
        }

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_task_display_cache(self, task_name=None, save_path=None, tmdb_id=None):
        """按任务或 TMDB 节目删除展示快照。"""
        cursor = self.conn.cursor()
        if tmdb_id is not None:
            cursor.execute('DELETE FROM task_display_cache WHERE tmdb_id=?', (int(tmdb_id),))
        elif task_name is not None:
            name = str(task_name or '').strip()
            if save_path is None:
                cursor.execute('DELETE FROM task_display_cache WHERE task_name=?', (name,))
            else:
                cursor.execute(
                    'DELETE FROM task_display_cache WHERE task_name=? AND save_path=?',
                    (name, normalize_save_path(save_path)),
                )
        else:
            cursor.execute('DELETE FROM task_display_cache')
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_task_status_override(self, task_name: str, save_path='', **values):
        """写入任务级手动状态覆盖。当前只支持 ended。"""
        name = str(task_name or '').strip()
        if not name:
            return
        path = normalize_save_path(save_path)
        status = str(values.get('status_override') or 'ended').strip().lower()
        if status != 'ended':
            raise ValueError('不支持的任务状态覆盖')
        cursor = self.conn.cursor()
        cursor.execute('''
        INSERT INTO task_status_override (
            task_name, save_path, tmdb_id, season_number, status_override, note, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_name, save_path) DO UPDATE SET
            tmdb_id=excluded.tmdb_id,
            season_number=excluded.season_number,
            status_override=excluded.status_override,
            note=excluded.note,
            updated_at=excluded.updated_at
        ''', (
            name,
            path,
            values.get('tmdb_id'),
            values.get('season_number'),
            status,
            values.get('note') or '',
            values.get('updated_at'),
        ))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_status_override(self, task_name: str, save_path=''):
        name = str(task_name or '').strip()
        if not name:
            return None
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT task_name, save_path, tmdb_id, season_number, status_override, note, updated_at
            FROM task_status_override
            WHERE task_name=? AND save_path=?
        ''', (name, normalize_save_path(save_path)))
        row = cursor.fetchone()
        if not row:
            return None
        columns = [column[0] for column in cursor.description]
        return dict(zip(columns, row))

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_task_status_override_map(self):
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM task_status_override')
        columns = [column[0] for column in cursor.description]
        return {
            (str(row[0] or '').strip(), normalize_save_path(row[1])): dict(zip(columns, row))
            for row in (cursor.fetchall() or [])
        }

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_task_status_override(self, task_name=None, save_path=None):
        cursor = self.conn.cursor()
        if task_name is None:
            cursor.execute('DELETE FROM task_status_override')
        elif save_path is None:
            cursor.execute('DELETE FROM task_status_override WHERE task_name=?', (str(task_name or '').strip(),))
        else:
            cursor.execute(
                'DELETE FROM task_status_override WHERE task_name=? AND save_path=?',
                (str(task_name or '').strip(), normalize_save_path(save_path)),
            )
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def rename_task_status_override(self, old_task_name: str, new_task_name: str, save_path=''):
        """任务改名时迁移手动状态，避免状态继续挂在旧任务名上。"""
        old_name = str(old_task_name or '').strip()
        new_name = str(new_task_name or '').strip()
        if not old_name or not new_name or old_name == new_name:
            return
        path = normalize_save_path(save_path)
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT tmdb_id, season_number, status_override, note, updated_at
            FROM task_status_override
            WHERE task_name=? AND save_path=?
        ''', (old_name, path))
        row = cursor.fetchone()
        if row:
            cursor.execute(
                'DELETE FROM task_status_override WHERE task_name=? AND save_path=?',
                (old_name, path),
            )
            cursor.execute('''
                INSERT INTO task_status_override
                    (task_name, save_path, tmdb_id, season_number, status_override, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_name, save_path) DO UPDATE SET
                    tmdb_id=excluded.tmdb_id,
                    season_number=excluded.season_number,
                    status_override=excluded.status_override,
                    note=excluded.note,
                    updated_at=excluded.updated_at
            ''', (new_name, path, row[0], row[1], row[2], row[3], row[4]))
            self.conn.commit()

    # --------- 扩展：管理季与集清理/更新工具方法 ---------
    @retry_on_locked(max_retries=3, base_delay=0.1)
    def purge_seasons_not_in(self, tmdb_id: int, keep_season_numbers):
        """删除该节目中不在保留列表里的季、集和季指标。

        保留列表为空时不删除，避免一次空清理把整部剧的季数据清掉。
        """
        keep = []
        seen = set()
        for value in keep_season_numbers or []:
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number <= 0 or number in seen:
                continue
            seen.add(number)
            keep.append(number)
        if not keep:
            return
        cursor = self.conn.cursor()
        placeholders = ','.join(['?'] * len(keep))
        params = [int(tmdb_id)] + keep
        cursor.execute(
            f'DELETE FROM episodes WHERE tmdb_id=? AND season_number NOT IN ({placeholders})',
            params,
        )
        cursor.execute(
            f'DELETE FROM seasons WHERE tmdb_id=? AND season_number NOT IN ({placeholders})',
            params,
        )
        try:
            cursor.execute(
                f'DELETE FROM season_metrics WHERE tmdb_id=? AND season_number NOT IN ({placeholders})',
                params,
            )
        except Exception:
            pass
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def purge_other_seasons(self, tmdb_id: int, keep_season_number: int):
        """清除除指定季之外的所有季与对应集数据。

        同一节目有多个任务季时不要调用这个方法，改用 purge_seasons_not_in。
        """
        self.purge_seasons_not_in(tmdb_id, [keep_season_number])

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def delete_season(self, tmdb_id: int, season_number: int):
        """删除指定季及其所有集数据"""
        cursor = self.conn.cursor()
        cursor.execute('DELETE FROM episodes WHERE tmdb_id=? AND season_number=?', (tmdb_id, season_number))
        cursor.execute('DELETE FROM seasons WHERE tmdb_id=? AND season_number=?', (tmdb_id, season_number))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def prune_season_episodes_not_in(self, tmdb_id: int, season_number: int, valid_episode_numbers):
        """删除本地该季中不在 valid_episode_numbers 列表内的所有集
        
        参数:
            tmdb_id: 节目 TMDB ID
            season_number: 季编号
            valid_episode_numbers: 允许保留的集号列表
        """
        try:
            cursor = self.conn.cursor()
            # 当 TMDB 返回空集时，表示该季应无集，直接清空该季的 episodes
            if not valid_episode_numbers:
                cursor.execute('DELETE FROM episodes WHERE tmdb_id=? AND season_number=?', (tmdb_id, season_number))
                self.conn.commit()
                return
            # 动态占位符
            placeholders = ','.join(['?'] * len(valid_episode_numbers))
            params = [tmdb_id, season_number] + [int(x) for x in valid_episode_numbers]
            cursor.execute(
                f'SELECT episode_number FROM episodes WHERE tmdb_id=? AND season_number=? AND episode_number NOT IN ({placeholders})',
                params
            )
            to_delete = [row[0] for row in (cursor.fetchall() or [])]
            if to_delete:
                placeholders_del = ','.join(['?'] * len(to_delete))
                params_del = [tmdb_id, season_number] + to_delete
                cursor.execute(
                    f'DELETE FROM episodes WHERE tmdb_id=? AND season_number=? AND episode_number IN ({placeholders_del})',
                    params_del
                )
            self.conn.commit()
        except Exception:
            # 静默失败，避免影响主流程
            pass

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def update_show_latest_season_number(self, tmdb_id: int, latest_season_number: int):
        """更新 shows.latest_season_number"""
        cursor = self.conn.cursor()
        cursor.execute('UPDATE shows SET latest_season_number=? WHERE tmdb_id=?', (latest_season_number, tmdb_id))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def update_show_poster(self, tmdb_id: int, poster_local_path: str, is_custom_poster: int = 0):
        """更新节目的海报路径和自定义标记"""
        cursor = self.conn.cursor()
        cursor.execute('UPDATE shows SET poster_local_path=?, is_custom_poster=? WHERE tmdb_id=?', (poster_local_path, is_custom_poster, tmdb_id))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_all_shows(self):
        """获取所有节目"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM shows')
        columns = [description[0] for description in cursor.description]
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows]

    # ==================== emby_items ====================

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_emby_item(self, emby_id: str, name: str, original_title: str, year: str,
                         item_type: str, provider_tmdb: str, provider_imdb: str,
                         provider_tvdb: str, season_numbers: str, last_updated: int,
                         season_imdb_ids: str = ""):
        """单条写入 Emby 媒体条目"""
        cursor = self.conn.cursor()
        cursor.execute('''
        INSERT INTO emby_items (emby_id, name, original_title, year, item_type,
            provider_tmdb, provider_imdb, provider_tvdb, season_numbers,
            season_imdb_ids, last_updated)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(emby_id) DO UPDATE SET
            name=excluded.name,
            original_title=excluded.original_title,
            year=excluded.year,
            item_type=excluded.item_type,
            provider_tmdb=excluded.provider_tmdb,
            provider_imdb=excluded.provider_imdb,
            provider_tvdb=excluded.provider_tvdb,
            season_numbers=excluded.season_numbers,
            season_imdb_ids=excluded.season_imdb_ids,
            last_updated=excluded.last_updated
        ''', (emby_id, name, original_title, year, item_type,
              provider_tmdb, provider_imdb, provider_tvdb, season_numbers,
              season_imdb_ids, last_updated))
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_emby_items_batch(self, items: list):
        """批量写入 Emby 媒体条目，items 为 dict 列表"""
        if not items:
            return
        cursor = self.conn.cursor()
        rows = [(
            it.get('emby_id', ''), it.get('name', ''), it.get('original_title', ''),
            it.get('year', ''), it.get('item_type', ''), it.get('provider_tmdb', ''),
            it.get('provider_imdb', ''), it.get('provider_tvdb', ''),
            it.get('season_numbers', ''), it.get('season_imdb_ids', ''),
            it.get('last_updated', 0)
        ) for it in items]
        cursor.executemany('''
        INSERT INTO emby_items (emby_id, name, original_title, year, item_type,
            provider_tmdb, provider_imdb, provider_tvdb, season_numbers,
            season_imdb_ids, last_updated)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(emby_id) DO UPDATE SET
            name=excluded.name,
            original_title=excluded.original_title,
            year=excluded.year,
            item_type=excluded.item_type,
            provider_tmdb=excluded.provider_tmdb,
            provider_imdb=excluded.provider_imdb,
            provider_tvdb=excluded.provider_tvdb,
            season_numbers=excluded.season_numbers,
            season_imdb_ids=excluded.season_imdb_ids,
            last_updated=excluded.last_updated
        ''', rows)
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_emby_season_imdb_batch(self, items: list):
        """批量更新「剧集 → 季号 → IMDb」映射，items 为 [{emby_id, season_imdb_ids}, ...]"""
        if not items:
            return
        cursor = self.conn.cursor()
        cursor.executemany(
            'UPDATE emby_items SET season_imdb_ids=? WHERE emby_id=?',
            [(it.get('season_imdb_ids', ''), it.get('emby_id', '')) for it in items],
        )
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_emby_season_imdb_map(self):
        """读取 {emby_id: season_imdb_ids}，用于增量复用上次的季级 IMDb 结果"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT emby_id, season_numbers, season_imdb_ids FROM emby_items')
        return {
            row[0]: {'season_numbers': row[1] or '', 'season_imdb_ids': row[2] or ''}
            for row in cursor.fetchall()
        }

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def clear_emby_items(self):
        """清空 emby_items 表（全量拉取前调用）"""
        cursor = self.conn.cursor()
        cursor.execute('DELETE FROM emby_items')
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_all_emby_items(self):
        """获取全部 Emby 媒体条目，用于内存匹配"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM emby_items')
        columns = [description[0] for description in cursor.description]
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows]

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_emby_item_count(self):
        """获取 Emby 媒体条目数量"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT COUNT(*) FROM emby_items')
        return cursor.fetchone()[0]

    # ==================== emby_imdb_lookup ====================

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_emby_imdb_lookup(self, imdb_ids: list):
        """批量读取 IMDb 反查缓存，返回 {imdb_id: {emby_id, item_type, series_emby_id, season_number, last_updated}}"""
        imdb_ids = [str(i or '').strip().lower() for i in (imdb_ids or []) if str(i or '').strip()]
        if not imdb_ids:
            return {}
        cursor = self.conn.cursor()
        result = {}
        # 分批查询，避免 SQL 变量个数超限
        for start in range(0, len(imdb_ids), 500):
            chunk = imdb_ids[start:start + 500]
            placeholders = ','.join('?' for _ in chunk)
            cursor.execute(
                f'SELECT imdb_id, emby_id, item_type, series_emby_id, season_number, last_updated '
                f'FROM emby_imdb_lookup WHERE imdb_id IN ({placeholders})',
                chunk,
            )
            columns = [c[0] for c in cursor.description]
            for row in cursor.fetchall():
                row_dict = dict(zip(columns, row))
                result[row_dict['imdb_id']] = row_dict
        return result

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_emby_imdb_lookup(self, rows: list):
        """批量写入 IMDb 反查缓存，rows 为 dict 列表（未命中的行 emby_id 留空）"""
        if not rows:
            return
        cursor = self.conn.cursor()
        cursor.executemany('''
        INSERT INTO emby_imdb_lookup (imdb_id, emby_id, item_type, series_emby_id, season_number, last_updated)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(imdb_id) DO UPDATE SET
            emby_id=excluded.emby_id,
            item_type=excluded.item_type,
            series_emby_id=excluded.series_emby_id,
            season_number=excluded.season_number,
            last_updated=excluded.last_updated
        ''', [(
            r.get('imdb_id', ''), r.get('emby_id', ''), r.get('item_type', ''),
            r.get('series_emby_id', ''), r.get('season_number'), r.get('last_updated', 0),
        ) for r in rows])
        self.conn.commit()

    # ==================== feiniu_items ====================

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_feiniu_items_batch(self, items: list):
        """批量写入飞牛影视媒体条目，items 为 dict 列表"""
        if not items:
            return
        cursor = self.conn.cursor()
        rows = [(
            it.get('feiniu_id', ''), it.get('name', ''), it.get('original_title', ''),
            it.get('year', ''), it.get('item_type', ''), it.get('provider_tmdb', ''),
            it.get('provider_imdb', ''), it.get('provider_tvdb', ''),
            it.get('season_numbers', ''), int(it.get('season_checked_at') or 0),
            int(it.get('last_updated') or 0),
        ) for it in items]
        cursor.executemany('''
        INSERT INTO feiniu_items (feiniu_id, name, original_title, year, item_type,
            provider_tmdb, provider_imdb, provider_tvdb, season_numbers,
            season_checked_at, last_updated)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(feiniu_id) DO UPDATE SET
            name=excluded.name,
            original_title=excluded.original_title,
            year=excluded.year,
            item_type=excluded.item_type,
            provider_tmdb=excluded.provider_tmdb,
            provider_imdb=excluded.provider_imdb,
            provider_tvdb=excluded.provider_tvdb,
            season_numbers=excluded.season_numbers,
            season_checked_at=excluded.season_checked_at,
            last_updated=excluded.last_updated
        ''', rows)
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def clear_feiniu_items(self):
        """清空 feiniu_items 表（全量拉取前调用）"""
        cursor = self.conn.cursor()
        cursor.execute('DELETE FROM feiniu_items')
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_all_feiniu_items(self):
        """获取全部飞牛影视媒体条目，字段形状与 emby_items 对齐，供共享匹配器使用"""
        cursor = self.conn.cursor()
        cursor.execute('''
        SELECT feiniu_id AS emby_id, name, original_title, year, item_type,
            provider_tmdb, provider_imdb, provider_tvdb, season_numbers,
            '' AS season_imdb_ids, last_updated
        FROM feiniu_items
        ''')
        columns = [description[0] for description in cursor.description]
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows]

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_feiniu_item_count(self):
        """获取飞牛影视媒体条目数量"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT COUNT(*) FROM feiniu_items')
        return cursor.fetchone()[0]

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_feiniu_season_cache(self):
        """读取季缓存 {feiniu_id: {season_numbers, season_checked_at}}，供增量复用"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT feiniu_id, season_numbers, season_checked_at FROM feiniu_items')
        return {
            row[0]: {
                'season_numbers': row[1] or '',
                'season_checked_at': int(row[2] or 0),
            }
            for row in cursor.fetchall()
        }

    # ==================== douban_imdb_cache ====================

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def upsert_douban_imdb_cache(self, items: list):
        """批量写入豆瓣 IMDb 缓存，items 为 dict 列表"""
        if not items:
            return
        cursor = self.conn.cursor()
        rows = [(
            str(it.get('subject_id', '') or ''),
            it.get('title', '') or '',
            str(it.get('year', '') or ''),
            it.get('imdb_id', '') or '',
            1 if it.get('is_tv') else 0,
            it.get('status', '') or '',
            int(it.get('last_updated', 0) or 0),
        ) for it in items if str(it.get('subject_id', '') or '').strip()]
        if not rows:
            return
        cursor.executemany('''
        INSERT INTO douban_imdb_cache (subject_id, title, year, imdb_id, is_tv, status, last_updated)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(subject_id) DO UPDATE SET
            title=excluded.title,
            year=excluded.year,
            imdb_id=excluded.imdb_id,
            is_tv=excluded.is_tv,
            status=excluded.status,
            last_updated=excluded.last_updated
        ''', rows)
        self.conn.commit()

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_douban_imdb_cache(self, subject_ids: list):
        """按豆瓣 subject id 批量取缓存，返回 {subject_id: row_dict}"""
        ids = [str(s).strip() for s in (subject_ids or []) if str(s).strip()]
        if not ids:
            return {}
        cursor = self.conn.cursor()
        result = {}
        # SQLite 变量上限通常为 999，分批查询
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            placeholders = ','.join('?' for _ in chunk)
            cursor.execute(
                f'SELECT * FROM douban_imdb_cache WHERE subject_id IN ({placeholders})',
                chunk
            )
            columns = [description[0] for description in cursor.description]
            for row in cursor.fetchall():
                record = dict(zip(columns, row))
                result[str(record.get('subject_id'))] = record
        return result

    @retry_on_locked(max_retries=3, base_delay=0.1)
    def get_douban_imdb_cache_count(self):
        """获取豆瓣 IMDb 缓存条目数量"""
        cursor = self.conn.cursor()
        cursor.execute('SELECT COUNT(*) FROM douban_imdb_cache')
        return cursor.fetchone()[0]
