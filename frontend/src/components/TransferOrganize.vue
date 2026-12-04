<script>
const taskStatuses = {
  candidate: { label: '待预览', badge: 'badge-info' },
  pending: { label: '待核验', badge: 'badge-warning' },
  already_classified: { label: '已分类', badge: 'badge-success' },
  fixed: { label: '固定目录', badge: 'badge-secondary' },
  disabled: { label: '未启用分类', badge: 'badge-secondary' }
};
const previewStatuses = { ...taskStatuses, ready: { label: '可移动', badge: 'badge-info' } };
const skipped = { label: '已跳过', badge: 'badge-secondary' };
const endpoint = '/api/transfer_organize';

function taskKey(task) {
  return JSON.stringify([task.task_name, task.task_save_path]);
}

function responseData({ data }, fallback) {
  if (data?.success !== true || !data.data) throw new Error(data?.message || fallback);
  return data.data;
}

function errorMessage(error, fallback) {
  return error.response?.data?.message || error.message || fallback;
}

export default {
  props: { active: { type: Boolean, default: true } },
  emits: ['changed'],
  data() {
    return {
      taskStatuses,
      items: [],
      classificationEnabled: null,
      query: '',
      statusFilter: '',
      request: '',
      preview: null,
      confirmed: false,
      moveResult: null,
      error: ''
    };
  },
  computed: {
    filteredTasks() {
      const search = this.query.trim().toLowerCase();
      return this.items.filter(item => {
        if (this.statusFilter && item.status !== this.statusFilter) return false;
        return !search || [item.task_name, item.task_save_path, item.source_path, item.target_path]
          .some(value => value?.toLowerCase().includes(search));
      });
    },
    canMove() {
      const preview = this.preview;
      return preview?.can_move === true && ['ready', 'pending'].includes(preview.status) &&
        !!preview.source_path && !!preview.target_path && preview.source_fid != null && preview.source_fid !== '';
    },
    progress() {
      return { tasks: '正在读取任务…', preview: '正在获取整理预览…', move: '正在处理目录移动…' }[this.request];
    }
  },
  watch: {
    active(active) {
      if (!active) {
        this.$refs.panel.open = false;
        this.clearPreview();
      }
    }
  },
  methods: {
    taskKey,
    statusInfo(status) {
      return previewStatuses[status] || skipped;
    },
    clearPreview() {
      this.preview = null;
      this.confirmed = false;
    },
    onToggle(event) {
      if (event.currentTarget.open && this.active) {
        void this.loadTasks();
      } else {
        this.clearPreview();
      }
    },
    async loadTasks() {
      if (this.request) return;
      this.request = 'tasks';
      this.clearPreview();
      this.error = '';
      const fallback = '读取整理任务失败';
      try {
        const data = responseData(await axios.get(endpoint + '/tasks'), fallback);
        if (!Array.isArray(data.items) || typeof data.classification_enabled !== 'boolean') throw new Error(fallback);
        this.items = data.items;
        this.classificationEnabled = data.classification_enabled;
      } catch (error) {
        this.error = errorMessage(error, fallback);
      } finally {
        this.request = '';
      }
    },
    async previewTask(task) {
      if (this.request) return;
      const { task_name, task_save_path } = task;
      this.request = 'preview';
      this.confirmed = false;
      this.preview = { task_name, task_save_path };
      this.error = '';
      const fallback = '获取整理预览失败';
      try {
        const preview = responseData(await axios.post(endpoint + '/preview', { task_name, task_save_path }), fallback);
        if (!this.preview || !this.active || !this.$refs.panel?.open) return;
        if (taskKey(preview) !== taskKey(task)) throw new Error('任务信息已变更，请刷新列表后重试');
        this.preview = preview;
        this.moveResult = null;
        this.$nextTick(() => this.$refs.previewTitle?.focus());
      } catch (error) {
        this.clearPreview();
        this.error = errorMessage(error, fallback);
      } finally {
        this.request = '';
      }
    },
    async moveDirectory() {
      if (this.request || !this.canMove || !this.confirmed || !this.active || !this.$refs.panel?.open) return;
      const { task_name, task_save_path, source_path, target_path, source_fid } = this.preview;
      this.request = 'move';
      this.confirmed = false;
      this.moveResult = null;
      this.error = '';
      const fallback = '目录移动请求失败';
      try {
        const result = responseData(await axios.post(endpoint + '/move', {
          task_name, task_save_path, source_path, target_path, source_fid
        }), fallback);
        if (result.status !== 'moved' && result.status !== 'pending') throw new Error(fallback);
        this.moveResult = result;
        if (result.status === 'moved') this.$emit('changed');
      } catch (error) {
        this.error = errorMessage(error, fallback);
      } finally {
        this.clearPreview();
        this.request = '';
      }
      if (this.moveResult && this.active && this.$refs.panel?.open) await this.loadTasks();
    }
  }
};
</script>

<template>
  <details ref="panel" class="organize-panel rounded px-3 py-2 mb-3" @toggle="onToggle">
    <summary class="font-weight-bold">旧媒体分类整理</summary>
    <p class="small text-muted my-2">
      按当前分类规则整理第一个转存账号的任务目录。任务已删除时，可在文件列表中选择剧集或季目录进行分类整理。
    </p>
    <p v-if="classificationEnabled === false" class="alert alert-info small py-2 mb-2" role="status">
      自动分类已关闭。若有待核验的移动，可重新预览并按提示处理。
    </p>
    <div class="form-row align-items-end mb-2">
      <label class="col-sm-6 mb-2 mb-sm-0 small">
        搜索任务
        <input v-model="query" type="search" class="form-control form-control-sm" placeholder="任务名称或目录路径">
      </label>
      <label class="col-sm-4 mb-2 mb-sm-0 small">
        任务状态
        <select v-model="statusFilter" class="custom-select custom-select-sm">
          <option value="">全部状态</option>
          <option v-for="(detail, status) in taskStatuses" :key="status" :value="status">{{ detail.label }}</option>
        </select>
      </label>
      <div class="col-sm-2">
        <button type="button" class="btn btn-outline-secondary btn-sm" :disabled="!!request" @click="loadTasks">刷新任务</button>
      </div>
    </div>

    <p v-if="progress" class="small text-muted mb-2" role="status">{{ progress }}</p>
    <p v-if="error" class="alert alert-danger small py-2 mb-2" role="alert">{{ error }}</p>
    <div v-if="moveResult" class="alert small py-2 mb-2"
         :class="moveResult.status === 'moved' ? 'alert-success' : 'alert-warning'" role="status">
      <strong class="organize-path">{{ moveResult.task_name }}</strong>
      <template v-if="moveResult.status === 'moved'"> · {{ moveResult.message || '目录移动已完成。' }}</template>
      <template v-else>
        · {{ moveResult.message || '移动结果待核验。' }}
        <button type="button" class="btn btn-outline-secondary btn-sm ml-sm-2" :disabled="!!request"
                @click="previewTask(moveResult)">重新预览</button>
      </template>
    </div>

    <section v-if="preview && request !== 'preview'" class="organize-panel rounded p-3 mb-2" aria-labelledby="transferOrganizePreviewTitle">
      <h3 id="transferOrganizePreviewTitle" ref="previewTitle" class="h6 mb-2 organize-path" tabindex="-1">
        整理预览 · {{ preview.task_name }} <span class="badge" :class="statusInfo(preview.status).badge">{{ statusInfo(preview.status).label }}</span>
      </h3>
      <dl class="row small mb-2">
        <dt class="col-sm-3">任务原路径</dt><dd class="col-sm-9 organize-path">{{ preview.task_save_path }}</dd>
        <dt class="col-sm-3">源目录</dt><dd class="col-sm-9 organize-path">{{ preview.source_path || '—' }}</dd>
        <dt class="col-sm-3">目标目录</dt><dd class="col-sm-9 organize-path">{{ preview.target_path || '—' }}</dd>
        <template v-if="preview.rule_name">
          <dt class="col-sm-3">分类规则</dt><dd class="col-sm-9 organize-path">{{ preview.rule_name }}</dd>
        </template>
      </dl>
      <p v-if="preview.message" class="small mb-2 organize-path">{{ preview.message }}</p>
      <template v-if="canMove">
        <p class="small mb-2">
          {{ preview.status === 'pending' ? '此操作会核验上一次的移动结果，必要时继续移动整个任务目录。' : '此操作会移动整个任务目录，后续转存将使用目标目录。' }}
        </p>
        <label class="d-block small mb-2">
          <input v-model="confirmed" type="checkbox" :disabled="!!request"> 我已核对源目录和目标目录，同意按预览执行
        </label>
        <button type="button" class="btn btn-danger btn-sm mr-2" :disabled="!!request || !confirmed" @click="moveDirectory">
          {{ preview.status === 'pending' ? '核验并恢复' : '确认移动整个目录' }}
        </button>
      </template>
      <button v-else-if="preview.status === 'pending'" type="button" class="btn btn-outline-secondary btn-sm mr-2"
              :disabled="!!request" @click="previewTask(preview)">重新预览</button>
      <button type="button" class="btn btn-outline-secondary btn-sm" :disabled="!!request" @click="clearPreview">关闭预览</button>
    </section>

    <p v-if="filteredTasks.length" class="small text-muted mb-1">显示 {{ filteredTasks.length }} / {{ items.length }} 个任务</p>
    <ul v-if="filteredTasks.length" class="organize-items list-unstyled mb-1" aria-label="旧媒体任务">
      <li v-for="(item, index) in filteredTasks" :key="taskKey(item) + index" class="organize-row d-sm-flex align-items-sm-start justify-content-between py-2">
        <div class="organize-path mr-sm-3">
          <strong>{{ item.task_name }}</strong> <span class="badge" :class="statusInfo(item.status).badge">{{ statusInfo(item.status).label }}</span>
          <div class="small text-muted">任务原路径 · {{ item.task_save_path }}</div>
          <div v-if="item.source_path && item.source_path !== item.task_save_path" class="small text-muted">源目录 · {{ item.source_path }}</div>
          <div v-if="item.target_path" class="small text-muted">目标目录 · {{ item.target_path }}</div>
          <div v-if="item.message" class="small">{{ item.message }}</div>
        </div>
        <button v-if="item.can_preview" type="button" class="btn btn-outline-primary btn-sm flex-shrink-0 mt-2 mt-sm-0"
                :disabled="!!request" @click="previewTask(item)">{{ item.status === 'pending' ? '预览待核验移动' : '预览整理' }}</button>
      </li>
    </ul>
    <p v-else-if="classificationEnabled !== null && request !== 'tasks'" class="small text-muted mb-1">
      {{ items.length ? '没有符合筛选条件的任务。' : '暂无可列出的任务。' }}
    </p>
  </details>
</template>

<style scoped>
.organize-panel,
.organize-row + .organize-row {
  border-color: var(--glass-border);
  border-style: solid;
}
.organize-panel { border-width: 1px; }
.organize-row + .organize-row { border-width: 1px 0 0; }
summary { cursor: pointer; }
.organize-items { max-height: 22rem; overflow-y: auto; }
.organize-path { min-width: 0; overflow-wrap: anywhere; }
</style>
