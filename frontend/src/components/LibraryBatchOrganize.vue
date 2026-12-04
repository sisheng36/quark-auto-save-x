<script>
const endpoint = '/api/transfer_organize/library';
const groupSize = 4;
const rowStatuses = {
  previewing: { label: '待预览', badge: 'badge-secondary' },
  preview_failed: { label: '预览失败', badge: 'badge-danger' },
  ready: { label: '可移动', badge: 'badge-info' },
  skipped: { label: '已跳过', badge: 'badge-secondary' },
  omitted: { label: '未选择', badge: 'badge-secondary' },
  queued: { label: '等待移动', badge: 'badge-secondary' },
  moving: { label: '正在移动…', badge: 'badge-info' },
  moved: { label: '已移动', badge: 'badge-success' },
  pending: { label: '待核验', badge: 'badge-warning' },
  conflict: { label: '目录冲突', badge: 'badge-warning' },
  missing: { label: '找不到目录', badge: 'badge-warning' },
  rejected: { label: '移动失败', badge: 'badge-danger' },
  unverifiable: { label: '无法继续核验', badge: 'badge-warning' }
};

function directoryKey(directory) {
  return directory ? JSON.stringify([directory.account_index, directory.source_path, directory.source_fid]) : '';
}

function sameDirectory(result, directory) {
  return result?.source_path === directory.source_path && String(result.source_fid) === directory.source_fid;
}

function responseData(response, fallback) {
  if (response.data?.success === true && response.data.data) return response.data.data;
  throw Object.assign(new Error(response.data?.message || fallback), { response });
}

function errorMessage(error, fallback) {
  return error?.response?.data?.message || error?.message || fallback;
}

function readCandidates(data, directory) {
  if (data.account_index !== directory.account_index || !sameDirectory(data, directory) || !Array.isArray(data.items)) {
    throw new Error('候选目录与当前账号或目录不一致。');
  }
  const prefix = directory.source_path === '/' ? '/' : directory.source_path + '/';
  const seen = new Set();
  return data.items.map(item => {
    const path = item?.source_path;
    const fid = typeof item?.source_fid === 'string' || Number.isSafeInteger(item?.source_fid)
      ? String(item.source_fid) : '';
    const name = typeof path === 'string' && path.startsWith(prefix) ? path.slice(prefix.length) : '';
    if (!name || name.includes('/') || !fid.trim() || fid === '0' || seen.has(fid)) {
      throw new Error('返回的候选目录无效，请重新预览。');
    }
    seen.add(fid);
    return { source_path: path, source_fid: fid };
  });
}

function previewRow(source, item, accountIndex) {
  const ready = item?.status === 'ready';
  if (item?.account_index !== accountIndex || !sameDirectory(item, source) ||
      typeof item.status !== 'string' || item.can_move !== ready ||
      (ready && (typeof item.token !== 'string' || !item.token.trim() ||
        typeof item.target_path !== 'string' || !item.target_path.startsWith('/') || item.target_path === '/'))) {
    return { ...source, status: 'preview_failed', message: '返回的分类预览与候选目录不一致。' };
  }
  const { target_path, show_name, year, rule_name, message } = item;
  return {
    ...source, target_path, show_name, year, rule_name, message,
    status: ready ? 'ready' : 'skipped', selected: ready, token: ready ? item.token : ''
  };
}

export default {
  props: {
    active: { type: Boolean, default: true },
    accountIndex: { type: Number, required: true },
    accountName: { type: String, required: true },
    directory: { type: Object, default: null }
  },
  emits: ['changed'],
  data() {
    return { rowStatuses, nextId: 0, draft: null, batches: [], previewBusy: false };
  },
  computed: {
    currentDirectoryKey() {
      return directoryKey(this.directory);
    },
    draftIsCurrent() {
      return this.active && this.draft?.source.account_index === this.accountIndex &&
        directoryKey(this.draft.source) === this.currentDirectoryKey;
    },
    visiblePanels() {
      const batches = this.batches.filter(batch => batch.source.account_index === this.accountIndex);
      return this.draftIsCurrent ? [this.draft, ...batches] : batches;
    },
    operationBusy() {
      return this.batches.some(batch => batch.action);
    },
    selectedRows() {
      return this.draft?.rows?.filter(row => row.status === 'ready' && row.selected) || [];
    },
    canMove() {
      return this.draftIsCurrent && !this.previewBusy && !this.operationBusy && this.selectedRows.length > 0;
    }
  },
  watch: {
    draftIsCurrent(current) {
      if (!current) this.draft = null;
    }
  },
  methods: {
    openDraft() {
      if (!this.active || this.directory?.account_index !== this.accountIndex) return;
      this.draft = {
        id: ++this.nextId,
        source: Object.freeze({ ...this.directory, accountName: this.accountName }),
        targetRoot: '', rows: null, error: '', confirmed: false,
        busy: false, isBatch: false, action: '', completed: 0, total: 0
      };
      this.$nextTick(() => this.$refs.targetRoot?.[0]?.focus());
    },
    closeDraft() {
      this.draft = null;
      this.$nextTick(() => this.$refs.entry?.focus());
    },
    setTargetRoot(draft, targetRoot) {
      if (draft.busy) return;
      draft.targetRoot = targetRoot;
      draft.rows = null;
      draft.error = '';
      draft.confirmed = false;
    },
    previewOnEnter(event, draft) {
      if (event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      void this.previewDirectories(draft);
    },
    async previewDirectories(draft) {
      if (this.draft !== draft || !this.draftIsCurrent || this.previewBusy) return;
      const { account_index, source_path, source_fid } = draft.source;
      const scope = { account_index, source_path, source_fid };
      const target_root = draft.targetRoot.trim();
      const isCurrent = () => this.draft === draft && this.draftIsCurrent;
      const fallback = '读取候选目录失败';
      this.previewBusy = draft.busy = true;
      draft.rows = null;
      draft.completed = 0;
      draft.error = '';
      draft.confirmed = false;
      try {
        const data = responseData(await axios.post(endpoint + '/batch/candidates', scope), fallback);
        if (!isCurrent()) return;
        const candidates = readCandidates(data, scope);
        draft.rows = candidates.map(item => ({ ...item, status: 'previewing' }));
        const pendingFids = new Set(this.batches.filter(batch => batch.source.account_index === account_index)
          .flatMap(batch => batch.rows.filter(row => row.status === 'pending').map(row => row.source_fid)));
        let offset = 0;
        // 两个工作循环分组读取，失效的预览不会继续发出下一组请求。
        const previewGroups = async () => {
          while (isCurrent() && offset < candidates.length) {
            const start = offset;
            offset += groupSize;
            const items = candidates.slice(start, offset);
            const rows = await this.previewGroup(scope, target_root, items, pendingFids);
            if (!isCurrent()) return;
            draft.rows.splice(start, items.length, ...rows);
            draft.completed += items.length;
          }
        };
        await Promise.all([previewGroups(), previewGroups()]);
      } catch (error) {
        if (isCurrent()) draft.error = errorMessage(error, fallback);
      } finally {
        this.previewBusy = draft.busy = false;
      }
    },
    async previewGroup(scope, target_root, items, pendingFids) {
      const fallback = '此组分类预览失败';
      try {
        const data = responseData(await axios.post(endpoint + '/batch/preview', { ...scope, target_root, items }), fallback);
        if (!Array.isArray(data.items) || data.items.length !== items.length) {
          throw new Error('返回的预览结果数量与候选目录不一致。');
        }
        return items.map((source, index) => {
          const row = previewRow(source, data.items[index], scope.account_index);
          if (row.status === 'ready' && pendingFids.has(source.source_fid)) {
            return { ...row, status: 'skipped', selected: false, token: '', message: '此目录有移动结果待核验。' };
          }
          return row;
        });
      } catch (error) {
        const message = errorMessage(error, fallback);
        return items.map(item => ({ ...item, status: 'preview_failed', message }));
      }
    },
    moveSelected(draft) {
      if (this.draft !== draft || !this.canMove || !draft.confirmed) return;
      const rows = this.selectedRows;
      for (const row of draft.rows) {
        if (row.status !== 'ready') continue;
        row.status = row.selected ? 'queued' : 'omitted';
        row.message = '';
      }
      draft.isBatch = true;
      this.batches.unshift(draft);
      this.draft = null;
      return this.runBatch(draft, 'move', rows);
    },
    checkBatch(batch) {
      if (!this.active || batch.source.account_index !== this.accountIndex || this.operationBusy) return;
      const pending = batch.rows.filter(row => row.status === 'pending');
      if (pending.length) return this.runBatch(batch, 'check', pending);
    },
    async runBatch(batch, action, rows) {
      batch.action = action;
      batch.completed = 0;
      batch.total = rows.length;
      const movedFids = [];
      for (const row of rows) {
        if (action === 'move') row.status = 'moving';
        await this.requestOperation(row, action);
        if (row.status === 'moved') movedFids.push(row.source_fid);
        batch.completed += 1;
      }
      batch.action = '';
      if (action === 'move' || movedFids.length) {
        this.$emit('changed', { account_index: batch.source.account_index, source_fids: movedFids });
      }
    },
    async requestOperation(row, action) {
      const fallback = action === 'move' ? '移动请求失败' : '核验移动结果失败';
      try {
        const result = responseData(await axios.post(endpoint + '/' + action, { token: row.token }), fallback);
        if (!['moved', 'pending', 'conflict', 'missing'].includes(result.status) ||
            result.source_path !== row.source_path || result.target_path !== row.target_path) {
          throw new Error('返回的移动结果与预览不一致。');
        }
        row.status = result.status;
        row.message = result.message;
      } catch (error) {
        const response = error?.response;
        const rejected = response?.data?.success === false && !(response.status >= 500);
        if (action === 'move') row.status = rejected ? 'rejected' : 'pending';
        else if (rejected && response.status === 409) row.status = 'unverifiable';
        row.message = errorMessage(error, fallback);
      }
    },
    countStatus(batch, status) {
      return batch.rows.filter(row => row.status === status).length;
    },
    closeBatch(batch) {
      this.batches = this.batches.filter(item => item !== batch);
    }
  }
};
</script>

<template>
  <section class="library-batch-organize file-organize-tool" aria-label="批量分类整理"
           :class="{ 'file-organize-tool--expanded': visiblePanels.length }">
    <div class="file-organize-entry-row">
      <button type="button" ref="entry" class="btn btn-outline-secondary btn-sm file-organize-entry"
              :disabled="!active || !directory" :aria-expanded="draftIsCurrent"
              :aria-controls="draftIsCurrent ? 'libraryBatchDraft' : undefined"
              title="整理当前目录下的所有直接子目录" aria-describedby="libraryBatchOrganizeHint"
              @click="draftIsCurrent ? closeDraft() : openDraft()">
        <i class="bi bi-hdd-stack" aria-hidden="true"></i>
        <span>批量分类整理</span>
        <i class="bi bi-chevron-down file-organize-chevron" aria-hidden="true"></i>
      </button>
      <span id="libraryBatchOrganizeHint" :class="directory ? 'sr-only' : 'file-organize-hint text-muted'">
        {{ directory ? '整理当前目录下的所有直接子目录' : '等待读取当前目录' }}
      </span>
    </div>

    <div v-for="panel in visiblePanels" :key="panel.id" :id="panel.isBatch ? undefined : 'libraryBatchDraft'"
         class="file-organize-pane">
      <dl class="file-organize-paths">
        <dt>夸克账号</dt><dd>{{ panel.source.accountName }}</dd>
        <dt>源目录</dt><dd>{{ panel.source.source_path }}</dd>
      </dl>
      <template v-if="!panel.isBatch">
        <p class="text-muted mb-0">按当前分类规则整理此目录下的所有直接子目录。</p>
        <div class="file-organize-form">
          <div class="file-organize-field">
            <label for="libraryBatchTargetRoot">目标根目录</label>
            <div class="input-group input-group-sm file-organize-input">
              <div class="input-group-prepend" aria-hidden="true">
                <span class="input-group-text"><i class="bi bi-folder"></i></span>
              </div>
              <input id="libraryBatchTargetRoot" ref="targetRoot" type="text" class="form-control"
                     :value="panel.targetRoot" :disabled="panel.busy" aria-describedby="libraryBatchTargetRootHelp"
                     placeholder="例如 /media/剧集" @input="setTargetRoot(panel, $event.target.value)"
                     @keydown.enter="previewOnEnter($event, panel)">
            </div>
          </div>
          <div class="file-organize-actions">
            <button type="button" class="btn btn-primary btn-sm file-organize-action" :disabled="previewBusy"
                    @click="previewDirectories(panel)">
              <i class="bi bi-eye" aria-hidden="true"></i> {{ panel.rows ? '重新预览' : '预览分类' }}
            </button>
            <button type="button" class="btn btn-outline-secondary btn-sm file-organize-action" @click="closeDraft">关闭整理</button>
          </div>
          <p id="libraryBatchTargetRootHelp" class="file-organize-help text-muted mb-0">留空时使用已保存的剧集路径模板。</p>
        </div>
      </template>

      <p v-if="panel.error" class="alert alert-danger file-organize-note" role="alert">{{ panel.error }}</p>
      <p v-if="panel.busy" class="file-organize-status text-muted mb-0" role="status">
        <span class="spinner-border spinner-border-sm" aria-hidden="true"></span>
        {{ panel.rows ? '已预览 ' + panel.completed + ' / ' + panel.rows.length + ' 个目录' : '正在扫描所有直接子目录…' }}
      </p>
      <p v-else-if="!panel.isBatch && previewBusy" class="text-muted mb-0" role="status">正在等待上一次预览结束…</p>
      <p v-else-if="panel.rows && !panel.rows.length" class="text-muted mb-0" role="status">当前目录没有直接子目录。</p>
      <p v-else-if="panel.isBatch" class="file-organize-status mb-0" role="status">
        <template v-if="panel.action">
          <span class="spinner-border spinner-border-sm" aria-hidden="true"></span>
          <strong>{{ panel.action === 'move' ? '移动' : '核验' }}进度 {{ panel.completed }} / {{ panel.total }}</strong>
          <span v-if="panel.action === 'move'" class="text-muted"> · 请保持页面打开</span>
        </template>
        <template v-else>
          <span class="badge badge-pill badge-success">已移动 {{ countStatus(panel, 'moved') }} 个</span>
          <span class="badge badge-pill" :class="countStatus(panel, 'pending') ? 'badge-warning' : 'badge-secondary'">
            待核验 {{ countStatus(panel, 'pending') }} 个
          </span>
        </template>
      </p>
      <p v-else-if="panel.rows?.length" class="file-organize-status text-muted mb-0" role="status">
        已预览 {{ panel.rows.length }} 个目录
        <span class="badge badge-pill badge-info">已选 {{ selectedRows.length }} 个</span>
      </p>
      <div v-if="panel.action || (panel.busy && panel.rows?.length)" class="progress file-organize-progress" role="progressbar"
           :aria-label="panel.action === 'move' ? '移动目录进度' : panel.action === 'check' ? '核验目录进度' : '预览目录进度'"
           aria-valuemin="0" :aria-valuenow="panel.completed" :aria-valuemax="panel.action ? panel.total : panel.rows.length">
        <div class="progress-bar" :style="{ width: (panel.completed / (panel.action ? panel.total : panel.rows.length)) * 100 + '%' }"></div>
      </div>

      <div v-if="panel.rows?.length" class="file-organize-scroll" role="region" aria-label="目录整理结果" tabindex="0">
        <table class="table table-sm table-hover file-organize-table mb-0" aria-label="目录整理结果">
          <thead>
            <tr><th scope="col">目录</th><th scope="col" class="file-organize-status-column">状态</th></tr>
          </thead>
          <tbody>
            <tr v-for="row in panel.rows" :key="row.source_fid" class="library-batch-row"
                :class="{ 'file-organize-selected': row.status === 'ready' && row.selected }">
              <td>
                <label v-if="row.status === 'ready'" class="file-organize-check mb-0">
                  <input v-model="row.selected" type="checkbox" :disabled="panel.busy" @change="panel.confirmed = false">
                  <span>{{ row.source_path }}</span>
                </label>
                <div v-else><i class="bi bi-folder" aria-hidden="true"></i> {{ row.source_path }}</div>
                <div v-if="row.target_path" class="text-muted mt-1">目标目录 · {{ row.target_path }}</div>
                <div v-if="row.show_name || row.rule_name" class="text-muted">
                  {{ row.show_name }}<template v-if="row.year">（{{ row.year }}）</template><template v-if="row.rule_name"> · {{ row.rule_name }}</template>
                </div>
              </td>
              <td>
                <span class="badge badge-pill" :class="rowStatuses[row.status].badge">{{ rowStatuses[row.status].label }}</span>
                <div v-if="row.message" class="mt-1">{{ row.message }}</div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="panel.isBatch && !panel.action" class="file-organize-actions">
        <button v-if="countStatus(panel, 'pending')" type="button" class="btn btn-outline-primary btn-sm file-organize-action"
                :disabled="operationBusy" @click="checkBatch(panel)">
          <i class="bi bi-clock-history" aria-hidden="true"></i> 统一核验待定结果
        </button>
        <button v-else type="button" class="btn btn-outline-secondary btn-sm file-organize-action" @click="closeBatch(panel)">关闭结果</button>
      </div>
      <template v-else-if="!panel.isBatch && !panel.busy && selectedRows.length">
        <label class="file-organize-check mb-0">
          <input v-model="panel.confirmed" type="checkbox" :disabled="!canMove">
          <span>我已核对源目录和目标目录，同意移动选中的 {{ selectedRows.length }} 个目录及其内容</span>
        </label>
        <div class="file-organize-actions">
          <button type="button" class="btn btn-danger btn-sm file-organize-action" :disabled="!canMove || !panel.confirmed"
                  @click="moveSelected(panel)">
            <i class="bi bi-arrow-right" aria-hidden="true"></i> 确认移动 {{ selectedRows.length }} 个目录
          </button>
        </div>
      </template>
    </div>
  </section>
</template>
