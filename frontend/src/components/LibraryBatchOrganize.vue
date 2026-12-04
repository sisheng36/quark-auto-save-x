<script>
const endpoint = '/api/transfer_organize/library';
const groupSize = 4;
const statusLabels = {
  previewing: '待预览',
  preview_failed: '预览失败',
  ready: '可移动',
  skipped: '已跳过',
  omitted: '未选择',
  queued: '等待移动',
  moving: '正在移动…',
  moved: '已移动',
  pending: '待核验',
  conflict: '目录冲突',
  missing: '找不到目录',
  rejected: '移动失败',
  unverifiable: '无法继续核验'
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
    return { statusLabels, nextId: 0, draft: null, batches: [], previewBusy: false };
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
  <section class="library-batch-organize rounded px-3 py-2 mb-3" aria-label="批量分类整理">
    <div class="library-batch-actions d-flex align-items-center flex-wrap">
      <button type="button" ref="entry" class="btn btn-outline-primary btn-sm"
              :disabled="!active || !directory" :aria-expanded="draftIsCurrent"
              :aria-controls="draftIsCurrent ? 'libraryBatchDraft' : undefined"
              @click="draftIsCurrent ? closeDraft() : openDraft()">批量分类整理</button>
      <span class="small text-muted">整理当前目录下的所有直接子目录</span>
    </div>

    <div v-for="panel in visiblePanels" :key="panel.id" :id="panel.isBatch ? undefined : 'libraryBatchDraft'"
         class="library-batch-panel mt-2 pt-2">
      <p class="small mb-1">夸克账号 · {{ panel.source.accountName }}</p>
      <p class="small mb-2 library-batch-path">源目录 · {{ panel.source.source_path }}</p>
      <form v-if="!panel.isBatch" class="mb-2" @submit.prevent="previewDirectories(panel)">
        <label for="libraryBatchTargetRoot" class="small mb-1">目标根目录</label>
        <input id="libraryBatchTargetRoot" ref="targetRoot" type="text" class="form-control form-control-sm"
               :value="panel.targetRoot" :disabled="panel.busy" aria-describedby="libraryBatchTargetRootHelp"
               placeholder="例如 /media/剧集" @input="setTargetRoot(panel, $event.target.value)">
        <div id="libraryBatchTargetRootHelp" class="small text-muted mt-1 mb-2">留空时使用已保存的剧集路径模板。</div>
        <button type="submit" class="btn btn-primary btn-sm mr-2" :disabled="previewBusy">
          {{ panel.rows ? '重新预览' : '预览分类' }}
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" @click="closeDraft">关闭整理</button>
      </form>

      <p v-if="panel.error" class="alert alert-danger small py-2 mb-2" role="alert">{{ panel.error }}</p>
      <p v-if="panel.busy" class="small mb-2" role="status">
        {{ panel.rows ? '已预览 ' + panel.completed + ' / ' + panel.rows.length + ' 个目录' : '正在扫描所有直接子目录…' }}
      </p>
      <p v-else-if="!panel.isBatch && previewBusy" class="small mb-2" role="status">正在等待上一次预览结束…</p>
      <p v-else-if="panel.rows && !panel.rows.length" class="small mb-2" role="status">当前目录没有直接子目录。</p>
      <p v-else-if="panel.isBatch" class="small mb-2" role="status">
        <template v-if="panel.action">
          <strong>{{ panel.action === 'move' ? '移动' : '核验' }}进度 {{ panel.completed }} / {{ panel.total }}</strong>
          <span v-if="panel.action === 'move'"> · 请保持页面打开</span>
        </template>
        <strong v-else>已移动 {{ countStatus(panel, 'moved') }} 个 · 待核验 {{ countStatus(panel, 'pending') }} 个</strong>
      </p>
      <p v-else-if="panel.rows?.length" class="small mb-2" role="status">已预览 {{ panel.rows.length }} 个目录，已选 {{ selectedRows.length }} 个</p>

      <ul v-if="panel.rows?.length" class="library-batch-list list-unstyled small mb-2 pr-2" aria-label="目录整理结果" tabindex="0">
        <li v-for="row in panel.rows" :key="row.source_fid" class="library-batch-row py-2 library-batch-path">
          <label v-if="row.status === 'ready'" class="d-block mb-0">
            <input v-model="row.selected" type="checkbox" :disabled="panel.busy" @change="panel.confirmed = false">
            {{ row.source_path }}
          </label>
          <div v-else>{{ row.source_path }}</div>
          <div v-if="row.target_path" class="text-muted">目标目录 · {{ row.target_path }}</div>
          <div v-if="row.show_name || row.rule_name" class="text-muted">
            {{ row.show_name }}<template v-if="row.year">（{{ row.year }}）</template><template v-if="row.rule_name"> · {{ row.rule_name }}</template>
          </div>
          <div><strong>{{ statusLabels[row.status] }}</strong><template v-if="row.message"> · {{ row.message }}</template></div>
        </li>
      </ul>

      <template v-if="panel.isBatch && !panel.action">
        <button v-if="countStatus(panel, 'pending')" type="button" class="btn btn-outline-secondary btn-sm"
                :disabled="operationBusy" @click="checkBatch(panel)">统一核验待定结果</button>
        <button v-else type="button" class="btn btn-outline-secondary btn-sm" @click="closeBatch(panel)">关闭结果</button>
      </template>
      <template v-else-if="!panel.isBatch && !panel.busy && selectedRows.length">
        <label class="d-block small mb-2">
          <input v-model="panel.confirmed" type="checkbox" :disabled="!canMove">
          我已核对源目录和目标目录，同意移动选中的 {{ selectedRows.length }} 个目录及其内容
        </label>
        <button type="button" class="btn btn-danger btn-sm" :disabled="!canMove || !panel.confirmed"
                @click="moveSelected(panel)">确认移动 {{ selectedRows.length }} 个目录</button>
      </template>
    </div>
  </section>
</template>

<style scoped>
.library-batch-organize { border: 1px solid var(--glass-border); }
.library-batch-actions { gap: .5rem .75rem; }
.library-batch-panel, .library-batch-row + .library-batch-row { border-top: 1px solid var(--glass-border); }
.library-batch-list { max-height: 20rem; overflow: auto; }
.library-batch-path { min-width: 0; overflow-wrap: anywhere; }
</style>
