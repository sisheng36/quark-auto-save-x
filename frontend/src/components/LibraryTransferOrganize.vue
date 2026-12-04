<script>
const endpoint = '/api/transfer_organize/library';
const resultStatuses = {
  moving: { label: '正在移动目录…', style: 'alert-info' },
  pending: { label: '移动结果待核验', style: 'alert-warning' },
  moved: { label: '目录已移动', style: 'alert-success' },
  conflict: { label: '目录发生冲突', style: 'alert-warning' },
  missing: { label: '找不到目录', style: 'alert-warning' },
  unverifiable: { label: '无法继续核验，请在文件列表查看目录位置', style: 'alert-warning' },
  rejected: { label: '未能移动目录', style: 'alert-danger' }
};

function sourceKey(source) {
  return source ? JSON.stringify([source.account_index, source.source_path, String(source.source_fid)]) : '';
}

function responseData(response, fallback) {
  if (response.data?.success === true && response.data.data) return response.data.data;
  const error = new Error(response.data?.message || fallback);
  error.response = response;
  throw error;
}

function errorMessage(error, fallback) {
  return error.response?.data?.message || error.message || fallback;
}

export default {
  props: {
    active: { type: Boolean, default: true },
    accountIndex: { type: Number, required: true },
    accountName: { type: String, required: true },
    selection: { type: Object, default: null }
  },
  emits: ['changed'],
  data() {
    return {
      resultStatuses,
      source: null,
      targetRoot: '',
      preview: null,
      previewBusy: false,
      previewRequest: 0,
      confirmed: false,
      error: '',
      operations: []
    };
  },
  computed: {
    selectionKey() {
      return sourceKey(this.selection);
    },
    visibleOperations() {
      return this.operations.filter(operation => operation.source.account_index === this.accountIndex);
    },
    selectedDirectoryBusy() {
      if (!this.selection) return false;
      return this.visibleOperations.some(({ source, status }) =>
        (status === 'moving' || status === 'pending') &&
        (String(source.source_fid) === String(this.selection.source_fid) || source.source_path === this.selection.source_path)
      );
    },
    draftIsCurrent() {
      return this.active && this.source?.account_index === this.accountIndex &&
        sourceKey(this.source) === this.selectionKey;
    },
    canMove() {
      return this.draftIsCurrent && !this.selectedDirectoryBusy && !this.previewBusy &&
        this.preview?.status === 'ready' && this.preview.can_move === true &&
        typeof this.preview.token === 'string' && !!this.preview.token && !!this.preview.target_path;
    }
  },
  watch: {
    active(active) {
      if (!active) this.resetDraft();
    },
    accountIndex() {
      this.resetDraft();
    },
    selectionKey() {
      if (!this.draftIsCurrent) this.resetDraft();
    }
  },
  methods: {
    resetDraft() {
      this.previewRequest += 1;
      this.source = null;
      this.targetRoot = '';
      this.previewBusy = false;
      this.clearPreview();
    },
    clearPreview() {
      this.preview = null;
      this.confirmed = false;
      this.error = '';
    },
    openDraft() {
      if (!this.active || this.selection?.account_index !== this.accountIndex || this.selectedDirectoryBusy) return;
      this.resetDraft();
      this.source = Object.freeze({ ...this.selection, accountName: this.accountName });
      this.$nextTick(() => this.$refs.targetRoot?.focus());
    },
    closeDraft() {
      this.resetDraft();
      this.$nextTick(() => this.$refs.entry?.focus());
    },
    previewOnEnter(event) {
      if (event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      void this.previewDirectory();
    },
    async previewDirectory() {
      if (!this.draftIsCurrent || this.previewBusy || this.selectedDirectoryBusy) return;
      const { account_index, source_path, source_fid } = this.source;
      const body = { account_index, source_path, source_fid, target_root: this.targetRoot.trim() };
      const id = ++this.previewRequest;
      const isCurrent = () => id === this.previewRequest && this.draftIsCurrent;
      const fallback = '获取分类预览失败';
      this.clearPreview();
      this.previewBusy = true;
      try {
        const preview = responseData(await axios.post(endpoint + '/preview', body), fallback);
        if (!isCurrent()) return;
        if (preview.account_index !== account_index ||
            (preview.status === 'ready' && sourceKey(preview) !== sourceKey(this.source))) {
          throw new Error('预览与选中的账号或目录不一致，请重新选择。');
        }
        this.preview = preview;
        this.$nextTick(() => this.$refs.previewTitle?.focus());
      } catch (error) {
        if (isCurrent()) this.error = errorMessage(error, fallback);
      } finally {
        if (isCurrent()) this.previewBusy = false;
      }
    },
    moveDirectory() {
      if (!this.canMove || !this.confirmed) return;
      const { target_path, token } = this.preview;
      this.operations = this.operations.filter(operation => operation.token !== token);
      this.operations.unshift({ source: this.source, target_path, token, status: 'moving', message: '', error: '', request: '' });
      this.resetDraft();
      return this.requestOperation(this.operations[0], 'move');
    },
    checkMove(operation) {
      if (!this.active || operation.source.account_index !== this.accountIndex ||
          operation.status !== 'pending' || operation.request) return;
      return this.requestOperation(operation, 'check');
    },
    async requestOperation(operation, action) {
      const fallback = action === 'move' ? '移动请求失败' : '核验移动结果失败';
      operation.request = action;
      operation.error = '';
      try {
        const result = responseData(await axios.post(endpoint + '/' + action, { token: operation.token }), fallback);
        if (!['moved', 'pending', 'conflict', 'missing'].includes(result.status) ||
            result.source_path !== operation.source.source_path || result.target_path !== operation.target_path) {
          throw new Error('返回的移动结果与预览不一致。');
        }
        operation.status = result.status;
        operation.message = result.message;
        if (result.status === 'moved') this.$emit('changed', operation.source);
      } catch (error) {
        const response = error.response;
        const rejected = response?.data?.success === false && !(response.status >= 500);
        if (action === 'move') {
          // 无应答或 5xx 表示移动结果不明，保留凭证用于核验。
          operation.status = rejected ? 'rejected' : 'pending';
        } else if (rejected && response.status === 409) {
          // 核验凭证过期，或已失效。
          operation.status = 'unverifiable';
        }
        operation.error = errorMessage(error, fallback);
      } finally {
        operation.request = '';
      }
    },
    dismissResult(operation) {
      this.operations = this.operations.filter(item => item !== operation);
    }
  }
};
</script>

<template>
  <section class="library-transfer-organize file-organize-tool" aria-label="剧集目录分类整理"
           :class="{ 'file-organize-tool--expanded': source || visibleOperations.length }">
    <div class="file-organize-entry-row">
      <button type="button" ref="entry" class="btn btn-outline-secondary btn-sm file-organize-entry"
              :disabled="!active || !selection || selectedDirectoryBusy" :aria-expanded="!!source" aria-controls="libraryOrganizeDraft"
              aria-describedby="libraryOrganizeHint" @click="source ? closeDraft() : openDraft()">
        <i class="bi bi-folder" aria-hidden="true"></i>
        <span>分类整理</span>
        <i class="bi bi-chevron-down file-organize-chevron" aria-hidden="true"></i>
      </button>
      <span id="libraryOrganizeHint" class="file-organize-hint text-muted" :title="selection?.source_path">
        <template v-if="selectedDirectoryBusy">已选目录的移动结果待核验</template>
        <template v-else-if="selection">已选 1 个目录</template>
        <template v-else>选择一个剧集或季目录<span class="file-organize-shortcut">（Ctrl 或 ⌘ + 点击）</span></template>
      </span>
    </div>

    <div v-show="source" id="libraryOrganizeDraft" class="file-organize-pane">
      <template v-if="source">
        <dl class="file-organize-paths">
          <dt>夸克账号</dt><dd>{{ source.accountName }}</dd>
          <template v-if="!preview">
            <dt>源目录</dt><dd>{{ source.source_path }}</dd>
          </template>
        </dl>
        <div class="file-organize-form">
          <div class="file-organize-field">
            <label for="libraryOrganizeTargetRoot">目标根目录</label>
            <div class="input-group input-group-sm file-organize-input">
              <div class="input-group-prepend" aria-hidden="true">
                <span class="input-group-text"><i class="bi bi-folder"></i></span>
              </div>
              <input id="libraryOrganizeTargetRoot" ref="targetRoot" type="text" class="form-control"
                     :value="targetRoot" :disabled="previewBusy" aria-describedby="libraryOrganizeTargetRootHelp"
                     placeholder="例如 /media/剧集" @input="targetRoot = $event.target.value; clearPreview()"
                     @keydown.enter="previewOnEnter($event)">
            </div>
          </div>
          <div class="file-organize-actions">
            <button type="button" class="btn btn-primary btn-sm file-organize-action" :disabled="previewBusy"
                    @click="previewDirectory">
              <i class="bi bi-eye" aria-hidden="true"></i> {{ preview ? '重新预览' : '预览分类' }}
            </button>
            <button type="button" class="btn btn-outline-secondary btn-sm file-organize-action" @click="closeDraft">关闭整理</button>
          </div>
          <p id="libraryOrganizeTargetRootHelp" class="file-organize-help text-muted mb-0">留空时使用已保存的剧集路径模板。</p>
        </div>
        <p v-if="previewBusy" class="file-organize-status text-muted mb-0" role="status">
          <span class="spinner-border spinner-border-sm" aria-hidden="true"></span> 正在获取分类预览…
        </p>
        <p v-if="error" class="alert alert-danger file-organize-note" role="alert">{{ error }}</p>
        <section v-if="preview" class="file-organize-preview" aria-labelledby="libraryOrganizePreviewTitle">
          <div class="file-organize-heading">
            <h3 id="libraryOrganizePreviewTitle" ref="previewTitle" class="h6 mb-0" tabindex="-1">
              <i class="bi bi-eye" aria-hidden="true"></i> 分类预览
            </h3>
            <span class="badge badge-pill" :class="canMove ? 'badge-info' : 'badge-secondary'">{{ canMove ? '可移动' : '已跳过' }}</span>
          </div>
          <dl class="file-organize-paths">
            <dt>源目录</dt><dd>{{ source.source_path }}</dd>
            <dt>目标目录</dt><dd class="file-organize-target">{{ preview.target_path || '—' }}</dd>
            <dt>目标根目录</dt><dd>{{ preview.target_root || '—' }}</dd>
            <dt>识别剧名</dt><dd>{{ preview.show_name || '—' }}<template v-if="preview.year">（{{ preview.year }}）</template></dd>
            <dt>分类规则</dt><dd>{{ preview.rule_name || '—' }}</dd>
          </dl>
          <p v-if="preview.message || !canMove" class="mb-0">{{ preview.message || '当前目录无法分类移动。' }}</p>
          <template v-if="canMove">
            <label class="file-organize-check mb-0">
              <input v-model="confirmed" type="checkbox">
              <span>我已核对源目录和目标目录，同意移动这一个目录及其内容</span>
            </label>
            <div class="file-organize-actions">
              <button type="button" class="btn btn-danger btn-sm file-organize-action" :disabled="!confirmed" @click="moveDirectory">
                <i class="bi bi-arrow-right" aria-hidden="true"></i> 确认移动目录
              </button>
            </div>
          </template>
        </section>
      </template>
    </div>

    <div v-if="visibleOperations.length" class="file-organize-pane">
      <div v-for="operation in visibleOperations" :key="operation.token" class="alert file-organize-note"
           :class="resultStatuses[operation.status].style">
        <div role="status">
          <div class="file-organize-heading">
            <span v-if="operation.status === 'moving' || operation.request === 'check'" class="spinner-border spinner-border-sm" aria-hidden="true"></span>
            <i v-else-if="operation.status === 'moved'" class="bi bi-check-circle-fill" aria-hidden="true"></i>
            <i v-else-if="operation.status === 'pending'" class="bi bi-clock-history" aria-hidden="true"></i>
            <i v-else class="bi bi-exclamation-circle" aria-hidden="true"></i>
            <strong>{{ operation.request === 'check' ? '正在核验移动结果…' : resultStatuses[operation.status].label }}</strong>
            <span>{{ operation.source.accountName }}</span>
          </div>
          <dl class="file-organize-paths mt-1">
            <dt>源目录</dt><dd>{{ operation.source.source_path }}</dd>
            <dt>目标目录</dt><dd class="file-organize-target">{{ operation.target_path }}</dd>
          </dl>
          <p v-if="operation.message" class="mt-1 mb-0">{{ operation.message }}</p>
        </div>
        <p v-if="operation.error" class="mt-1 mb-0" role="alert">{{ operation.error }}</p>
        <button v-if="operation.status === 'pending'" type="button" class="btn btn-outline-secondary btn-sm file-organize-action mt-2"
                :disabled="!!operation.request" @click="checkMove(operation)">
          {{ operation.request === 'check' ? '正在核验…' : '核验移动结果' }}
        </button>
        <button v-else-if="operation.status !== 'moving'" type="button" class="btn btn-outline-secondary btn-sm file-organize-action mt-2"
                @click="dismissResult(operation)">关闭结果</button>
      </div>
    </div>
  </section>
</template>
