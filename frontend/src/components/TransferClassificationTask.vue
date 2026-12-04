<script>
import FilterSelect from './FilterSelect.vue';
import { isValidClassificationRoot, normalizeTaskPath, transferDestinationReasons } from './transferClassification.js';

const modes = [
  { value: 'auto', text: '自动（继承全局）' },
  { value: 'fixed', text: '固定原保存路径' }
];

export default {
  components: { FilterSelect },
  data() { return { modes }; },
  props: {
    modelValue: { type: Object, default: undefined },
    originalPath: { type: String, default: '' },
    destination: { type: Object, default: null },
    changed: { type: Boolean, default: false },
    draft: { type: Boolean, default: false }
  },
  emits: ['update:modelValue', 'browse', 'rename', 'reset'],
  computed: {
    mode() { return this.modelValue?.mode === 'fixed' ? 'fixed' : 'auto'; },
    root() { return this.modelValue?.root || ''; },
    validRoot() { return isValidClassificationRoot(this.root, this.originalPath); },
    destinationText() {
      if (this.destination) {
        const reason = this.destination.reason;
        const label = Object.hasOwn(transferDestinationReasons, reason) ? transferDestinationReasons[reason] : reason;
        return [label, this.destination.rule_name || this.destination.rule_id].filter(Boolean).join(' · ');
      }
      if (this.changed) return '任务路径或分类设置已修改，保存后重新判定';
      return '待任务运行时判定';
    }
  },
  methods: {
    update(mode, root) {
      this.$emit('update:modelValue', { mode, root: mode === 'fixed' ? '' : root });
    },
    normalizeRoot() {
      if (!this.validRoot) return;
      const normalized = normalizeTaskPath(this.root);
      if (normalized !== this.root) this.update(this.mode, normalized);
    }
  }
};
</script>

<template>
  <div class="task-form-grid">
    <label class="task-field mb-0">
      <span class="col-form-label">转存分类模式</span>
      <FilterSelect :options="modes" :model-value="mode" @update:model-value="update($event, root)" />
    </label>
    <div v-if="mode === 'auto'" class="task-field">
      <label class="d-block mb-0">
        <span class="col-form-label">分类根目录</span>
        <input type="text" class="form-control" :class="{ 'is-invalid': !validRoot }" :value="root"
               :aria-invalid="!validRoot || undefined" placeholder="留空从模板推断，例如 /影视/剧集"
               @input="update(mode, $event.target.value)" @blur="normalizeRoot">
      </label>
      <small v-if="!validRoot" class="text-danger d-block mt-1" role="status">请填写原保存路径或其任一上级目录。</small>
    </div>
    <div class="task-field task-field-full">
      <div class="destination-heading">
        <span class="col-form-label mb-0">实际转存目录</span>
        <span v-if="destination" class="badge"
              :class="['disabled', 'fixed'].includes(destination.reason) ? 'badge-secondary' : 'badge-light'">
          {{ ['disabled', 'fixed'].includes(destination.reason) ? '沿用原路径' : '已锁定' }}
        </span>
      </div>
      <p v-if="destination" class="destination-path mb-1">{{ destination.effective_save_path }}</p>
      <div class="destination-path small text-muted" aria-live="polite">{{ destinationText }}</div>
      <small v-if="!draft" class="text-muted d-block">更改原保存路径会切换实际目录，旧文件仍留在原处。</small>
      <div v-if="!draft" class="file-manager-action-btns mt-2">
        <button type="button" class="btn btn-sm btn-outline-secondary" :disabled="!destination" @click="$emit('browse')"><i class="bi bi-folder mr-1" aria-hidden="true"></i>浏览实际目录</button>
        <button type="button" class="btn btn-sm btn-outline-secondary" :disabled="!destination || destination.effective_save_path === '/'" @click="$emit('rename')"><i class="bi bi-pencil mr-1" aria-hidden="true"></i>批量命名</button>
        <button type="button" class="btn btn-sm btn-outline-danger text-danger" :disabled="!destination || destination.effective_save_path === '/'" @click="$emit('reset')"><i class="bi bi-arrow-clockwise mr-1" aria-hidden="true"></i>重置实际目录</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.destination-heading {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-bottom: 6px;
}

.destination-path {
  overflow-wrap: anywhere;
}
</style>
