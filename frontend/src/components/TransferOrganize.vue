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
      previewOpener: null,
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
      this.previewOpener = null;
      this.confirmed = false;
    },
    closePreview() {
      const opener = this.previewOpener;
      this.clearPreview();
      this.$nextTick(() => (opener?.isConnected && !opener.disabled ? opener : this.$refs.entry)?.focus());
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
    async previewTask(task, opener) {
      if (this.request) return;
      if (opener) this.previewOpener = opener;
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
  <details ref="panel" class="file-organize-tool" @toggle="onToggle">
    <summary ref="entry" class="btn btn-outline-secondary btn-sm file-organize-entry" aria-controls="transferOrganizeBody">
      <i class="bi bi-archive" aria-hidden="true"></i>
      <span>旧媒体分类整理</span>
      <i class="bi bi-chevron-down file-organize-chevron" aria-hidden="true"></i>
    </summary>

    <div id="transferOrganizeBody" class="file-organize-pane">
      <p class="text-muted mb-0">
        按当前分类规则整理第一个转存账号的任务目录。任务已删除时，可在文件列表中选择剧集或季目录进行分类整理。
      </p>
      <p v-if="classificationEnabled === false" class="alert alert-info file-organize-note" role="status">
        <i class="bi bi-exclamation-circle" aria-hidden="true"></i>
        自动分类已关闭。若有待核验的移动，可重新预览并按提示处理。
      </p>

      <div class="file-organize-form">
        <div class="file-organize-field">
          <label for="transferOrganizeQuery">搜索任务</label>
          <div class="input-group input-group-sm file-organize-input">
            <div class="input-group-prepend" aria-hidden="true">
              <span class="input-group-text"><i class="bi bi-search"></i></span>
            </div>
            <input id="transferOrganizeQuery" v-model="query" type="search" class="form-control" placeholder="任务名称或目录路径">
          </div>
        </div>
        <div class="file-organize-field file-organize-filter">
          <label for="transferOrganizeStatus">任务状态</label>
          <select id="transferOrganizeStatus" v-model="statusFilter" class="form-control form-control-sm">
            <option value="">全部状态</option>
            <option v-for="(detail, status) in taskStatuses" :key="status" :value="status">{{ detail.label }}</option>
          </select>
        </div>
        <button type="button" class="btn btn-outline-secondary btn-sm file-organize-action" :disabled="!!request" @click="loadTasks">
          <i class="bi bi-arrow-clockwise" aria-hidden="true"></i> 刷新任务
        </button>
      </div>

      <p v-if="progress" class="file-organize-status text-muted mb-0" role="status">
        <span class="spinner-border spinner-border-sm" aria-hidden="true"></span> {{ progress }}
      </p>
      <p v-if="error" class="alert alert-danger file-organize-note" role="alert">{{ error }}</p>
      <div v-if="moveResult" class="alert file-organize-note"
           :class="moveResult.status === 'moved' ? 'alert-success' : 'alert-warning'">
        <div role="status">
          <i class="bi" :class="moveResult.status === 'moved' ? 'bi-check-circle-fill' : 'bi-clock-history'" aria-hidden="true"></i>
          <strong>{{ moveResult.task_name }}</strong>
          <template v-if="moveResult.status === 'moved'"> · {{ moveResult.message || '目录移动已完成。' }}</template>
          <template v-else> · {{ moveResult.message || '移动结果待核验。' }}</template>
        </div>
        <button v-if="moveResult.status === 'pending'" type="button" class="btn btn-outline-secondary btn-sm file-organize-action mt-2"
                :disabled="!!request" @click="previewTask(moveResult, $event.currentTarget)">重新预览</button>
      </div>

      <section v-if="preview && request !== 'preview'" class="file-organize-preview" aria-labelledby="transferOrganizePreviewTitle">
        <div class="file-organize-heading">
          <h3 id="transferOrganizePreviewTitle" ref="previewTitle" class="h6 mb-0" tabindex="-1">
            <i class="bi bi-eye" aria-hidden="true"></i> 整理预览 · {{ preview.task_name }}
          </h3>
          <span class="badge badge-pill" :class="statusInfo(preview.status).badge">{{ statusInfo(preview.status).label }}</span>
        </div>
        <dl class="file-organize-paths">
          <dt>任务原路径</dt><dd>{{ preview.task_save_path }}</dd>
          <dt>源目录</dt><dd>{{ preview.source_path || '—' }}</dd>
          <dt>目标目录</dt><dd class="file-organize-target">{{ preview.target_path || '—' }}</dd>
          <template v-if="preview.rule_name">
            <dt>分类规则</dt><dd>{{ preview.rule_name }}</dd>
          </template>
        </dl>
        <p v-if="preview.message" class="mb-0">{{ preview.message }}</p>
        <template v-if="canMove">
          <p class="text-muted mb-0">
            {{ preview.status === 'pending' ? '此操作会核验上一次的移动结果，必要时继续移动整个任务目录。' : '此操作会移动整个任务目录，后续转存将使用目标目录。' }}
          </p>
          <label class="file-organize-check mb-0">
            <input v-model="confirmed" type="checkbox" :disabled="!!request">
            <span>我已核对源目录和目标目录，同意按预览执行</span>
          </label>
        </template>
        <div class="file-organize-actions">
          <button v-if="canMove" type="button" class="btn btn-danger btn-sm file-organize-action" :disabled="!!request || !confirmed" @click="moveDirectory">
            <i class="bi bi-arrow-right" aria-hidden="true"></i>
            {{ preview.status === 'pending' ? '核验并恢复' : '确认移动整个目录' }}
          </button>
          <button v-else-if="preview.status === 'pending'" type="button" class="btn btn-outline-secondary btn-sm file-organize-action"
                  :disabled="!!request" @click="previewTask(preview)">重新预览</button>
          <button type="button" class="btn btn-outline-secondary btn-sm file-organize-action" :disabled="!!request" @click="closePreview">关闭预览</button>
        </div>
      </section>

      <p v-if="filteredTasks.length" class="text-muted mb-0">显示 {{ filteredTasks.length }} / {{ items.length }} 个任务</p>
      <ul v-if="filteredTasks.length" class="file-organize-scroll file-organize-task-list list-unstyled mb-0"
          aria-label="旧媒体任务" tabindex="0">
        <li v-for="(item, index) in filteredTasks" :key="taskKey(item) + index" class="file-organize-task-row">
          <div class="file-organize-task-detail">
            <div class="file-organize-heading">
              <strong><i class="bi bi-folder" aria-hidden="true"></i> {{ item.task_name }}</strong>
              <span class="badge badge-pill" :class="statusInfo(item.status).badge">{{ statusInfo(item.status).label }}</span>
            </div>
            <div class="text-muted">任务原路径 · {{ item.task_save_path }}</div>
            <div v-if="item.source_path && item.source_path !== item.task_save_path" class="text-muted">源目录 · {{ item.source_path }}</div>
            <div v-if="item.target_path" class="text-muted">目标目录 · {{ item.target_path }}</div>
            <div v-if="item.message">{{ item.message }}</div>
          </div>
          <button v-if="item.can_preview" type="button" class="btn btn-outline-primary btn-sm file-organize-action"
                  :disabled="!!request" @click="previewTask(item, $event.currentTarget)">
            <i class="bi bi-eye" aria-hidden="true"></i> {{ item.status === 'pending' ? '预览待核验移动' : '预览整理' }}
          </button>
        </li>
      </ul>
      <p v-else-if="classificationEnabled !== null && request !== 'tasks'" class="text-muted mb-0">
        {{ items.length ? '没有符合筛选条件的任务。' : '暂无可列出的任务。' }}
      </p>
    </div>
  </details>
</template>
