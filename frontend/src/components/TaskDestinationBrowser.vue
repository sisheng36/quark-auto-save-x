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
  <div v-if="context">
    <div class="mb-2 text-break"><strong>原保存路径</strong> {{ context.params.task_save_path }}</div>
    <div class="mb-2 text-break"><strong>实际转存目录</strong> {{ context.params.save_path }}</div>
    <p v-if="directories.length" class="text-break">
      <button class="btn btn-link p-0" type="button" :disabled="loading" @click="goToDirectory(directories.length - 1)">返回上级</button>
      <span class="ml-2">{{ path }}</span>
    </p>
    <p v-if="error" class="text-danger mb-2" role="alert">{{ error }}</p>
    <p v-if="loading" class="text-muted" role="status">正在读取…</p>
    <p v-else-if="!error && !files.length" class="text-muted">目录为空</p>
    <div v-if="files.length" class="table-responsive">
      <table class="table table-sm mb-2">
        <thead><tr><th scope="col">名称</th><th v-if="preview" scope="col">命名预览</th></tr></thead>
        <tbody>
          <tr v-for="file in files" :key="file.fid">
            <td class="text-break">
              <button v-if="file.dir" type="button" :disabled="loading" class="btn btn-link text-left p-0" @click="openDirectory(file)"><i class="bi bi-folder" aria-hidden="true"></i> {{ file.file_name }}</button>
              <span v-else>{{ file.file_name }}</span>
            </td>
            <td v-if="preview" class="text-break">{{ preview.get(file.fid) || '—' }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="!directories.length && folderId !== null && context.params.save_path !== '/'" class="d-flex flex-wrap mt-2">
      <button type="button" class="btn btn-outline-primary btn-sm mr-2" :disabled="loading || !files.length" @click="runRename('preview')">预览任务命名规则</button>
      <button v-if="preview" type="button" class="btn btn-primary btn-sm mr-2" :disabled="loading || !renameFiles.length" @click="runRename('apply')">重命名 {{ renameFiles.length }} 项</button>
      <button type="button" class="btn btn-outline-secondary btn-sm" :disabled="loading || !canUndo" @click="runRename('undo')">撤销最近一次命名</button>
    </div>
  </div>
</template>
