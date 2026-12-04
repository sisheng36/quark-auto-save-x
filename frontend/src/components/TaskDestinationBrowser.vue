<script>
export default {
  props: { context: { type: Object, default: null } },
  data() {
    return { directories: [], files: [], folderId: null, preview: null, canUndo: false, loading: false, error: '', requestId: 0 };
  },
  computed: {
    path() {
      const root = this.context?.params.save_path || '/';
      return this.directories.length ? (root === '/' ? '' : root) + '/' + this.directories.join('/') : root;
    },
    renameFiles() {
      if (!this.preview) return [];
      return this.files.flatMap(file => {
        const newName = this.preview.get(file.fid);
        return !newName || newName.startsWith('×') || newName === file.file_name ? [] : [{ file_id: file.fid, old_name: file.file_name, new_name: newName }];
      });
    }
  },
  watch: {
    context(context) {
      // A response from a previous task must never populate a different task's file list.
      this.requestId += 1;
      this.directories = [];
      this.files = [];
      this.preview = null;
      this.folderId = null;
      this.canUndo = false;
      this.error = '';
      this.loading = false;
      if (context) this.load(context.startWithPreview);
    }
  },
  methods: {
    async load(startWithPreview = false) {
      const id = ++this.requestId;
      const params = this.context.params;
      this.loading = true;
      this.error = '';
      this.preview = null;
      this.files = [];
      this.folderId = null;
      this.canUndo = false;
      try {
        const { data } = await axios.get('/get_savepath_detail', { params: { ...params, path: this.path } });
        if (id !== this.requestId) return;
        if (!data.success) throw new Error(data.message || data.data?.error || '读取目录失败');
        const files = data.data?.list;
        if (!Array.isArray(files)) throw new Error(files?.error || '读取目录失败');
        this.files = files;
        if (!this.directories.length) {
          this.folderId = params.save_path === '/' ? '0' : data.data?.paths?.at(-1)?.fid ?? null;
          if (startWithPreview) await this.previewNames(id);
          if (id !== this.requestId || params.save_path === '/') return;
          const res = await axios.get('/api/has_rename_record', { params }).catch(() => null);
          if (id === this.requestId) this.canUndo = !!res?.data?.has_rename;
        }
      } catch (error) {
        if (id === this.requestId) this.error = error.response?.data?.message || error.message;
      } finally {
        if (id === this.requestId) this.loading = false;
      }
    },
    openDirectory(file) {
      if (this.loading) return;
      this.directories = [...this.directories, file.file_name];
      this.load();
    },
    goToDirectory(depth) {
      if (this.loading) return;
      this.directories = this.directories.slice(0, depth);
      this.load();
    },
    async previewNames(id) {
      const { params, naming } = this.context;
      const { data } = await axios.get('/preview_rename', { params: { ...params, ...naming, folder_id: this.folderId, page_size: 99999 } });
      if (id !== this.requestId) return;
      if (!data.success) throw new Error(data.message || '命名预览失败');
      this.preview = new Map((data.data || []).map(item => [item.file_id, item.new_name]));
    },
    async runRename(action) {
      if (this.loading || this.directories.length || this.folderId === null) return;
      const id = this.requestId;
      const params = this.context.params;
      this.loading = true;
      this.error = '';
      try {
        if (action === 'preview') {
          await this.previewNames(id);
          return;
        }
        const endpoint = action === 'undo' ? '/undo_rename' : '/batch_rename';
        const body = action === 'undo' ? params : { ...params, files: this.renameFiles };
        const { data } = await axios.post(endpoint, body);
        if (id !== this.requestId) return;
        if (!data.success) throw new Error(data.message || '重命名操作失败');
        this.$emit('changed', action === 'undo' ? '已撤销最近一次命名' : '已应用命名');
        await this.load();
      } catch (error) {
        if (id === this.requestId) this.error = error.response?.data?.message || error.message;
      } finally {
        if (id === this.requestId) this.loading = false;
      }
    }
  },
  emits: ['changed']
};
</script>

<template>
  <div v-if="context" class="task-destination-browser">
    <dl class="task-form-grid mb-3">
      <div class="task-field">
        <dt class="col-form-label">原保存路径</dt>
        <dd class="destination-path mb-0">{{ context.params.task_save_path }}</dd>
      </div>
      <div class="task-field">
        <dt class="col-form-label">实际转存目录</dt>
        <dd class="destination-path mb-0">{{ context.params.save_path }}</dd>
      </div>
    </dl>
    <div v-if="directories.length" class="task-field task-location mb-3">
      <button class="btn btn-outline-secondary btn-sm" type="button" :disabled="loading" @click="goToDirectory(directories.length - 1)"><i class="bi bi-chevron-left mr-1" aria-hidden="true"></i>返回上级</button>
      <span class="text-muted destination-path">{{ path }}</span>
    </div>
    <div v-if="!directories.length && folderId !== null && context.params.save_path !== '/'" class="file-manager-action-btns mb-3">
      <button type="button" class="btn btn-outline-secondary btn-sm" :disabled="loading || !files.length" @click="runRename('preview')"><i class="bi bi-eye mr-1" aria-hidden="true"></i>预览任务命名规则</button>
      <button v-if="preview" type="button" class="btn btn-primary btn-sm" :disabled="loading || !renameFiles.length" @click="runRename('apply')"><i class="bi bi-pencil mr-1" aria-hidden="true"></i>重命名 {{ renameFiles.length }} 项</button>
      <button type="button" class="btn btn-outline-secondary btn-sm" :disabled="loading || !canUndo" @click="runRename('undo')"><i class="bi bi-reply mr-1" aria-hidden="true"></i>撤销最近一次命名</button>
    </div>
    <table class="table table-hover table-sm selectable-files destination-files mb-0">
      <caption class="sr-only">实际转存目录文件</caption>
      <thead>
        <tr><th scope="col">文件名</th><th v-if="preview" scope="col">命名预览</th></tr>
      </thead>
      <tbody>
        <tr v-if="loading || error || !files.length" class="empty-state-row">
          <td :colspan="preview ? 2 : 1" class="text-center py-3">
            <span v-if="loading" class="text-muted" role="status"><span class="spinner-border spinner-border-sm mr-2" aria-hidden="true"></span>正在读取…</span>
            <span v-else-if="error" class="text-danger" role="alert">{{ error }}</span>
            <span v-else class="text-muted">目录为空</span>
          </td>
        </tr>
        <tr v-for="file in files" :key="file.fid">
          <td>
            <button v-if="file.dir" type="button" :disabled="loading" class="btn btn-text file-name p-0" @click="openDirectory(file)">
              <i class="bi bi-folder" aria-hidden="true"></i><span>{{ file.file_name }}</span>
            </button>
            <div v-else class="file-name">
              <i class="bi bi-file-earmark text-muted" aria-hidden="true"></i><span>{{ file.file_name }}</span>
            </div>
          </td>
          <td v-if="preview">{{ preview.get(file.fid) || '—' }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.destination-path,
.destination-files {
  font-size: var(--control-font-size);
  overflow-wrap: anywhere;
}

.task-location {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 10px;
}

.task-location .destination-path {
  flex: 1 1 12rem;
  min-width: 0;
}

.destination-files {
  table-layout: fixed;
}

.destination-files tbody tr {
  cursor: default;
}

.destination-files td,
.destination-files th {
  padding-inline: 8px;
}

.file-name {
  display: flex;
  align-items: baseline;
  gap: 6px;
  text-align: left;
  white-space: normal;
}

.file-name.btn-text {
  color: var(--text-primary);
}
</style>
