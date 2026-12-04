<script>
import { isValidClassificationRoot, normalizeTaskPath, transferDestinationReasons } from './transferClassification.js';

export default {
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
  <div class="border rounded p-2">
    <div class="form-row">
      <label class="col-md-4 mb-2">转存分类模式
        <select class="custom-select custom-select-sm" :value="mode" @change="update($event.target.value, root)">
          <option value="auto">自动（继承全局）</option>
          <option value="fixed">固定原保存路径</option>
        </select>
      </label>
      <label v-if="mode === 'auto'" class="col-md-8 mb-2">分类根目录
        <input type="text" class="form-control form-control-sm" :class="{ 'is-invalid': !validRoot }" :value="root"
               placeholder="留空从模板推断，例如 /影视/剧集" @input="update(mode, $event.target.value)" @blur="normalizeRoot">
        <small v-if="!validRoot" class="text-danger">请填写原保存路径或其任一上级目录。</small>
      </label>
    </div>
    <div class="text-break">
      <strong>实际转存目录</strong>
      <span v-if="destination" class="badge badge-light ml-1">{{ ['disabled', 'fixed'].includes(destination.reason) ? '沿用原路径' : '已锁定' }}</span>
      <span class="ml-1">{{ destination ? destination.effective_save_path : '待判定' }}</span>
    </div>
    <div class="small text-muted" aria-live="polite">{{ destinationText }}</div>
    <small v-if="!draft" class="text-muted d-block">更改原保存路径会切换实际目录，旧文件仍留在原处。</small>
    <div v-if="!draft" class="mt-2">
      <button type="button" class="btn btn-sm btn-outline-secondary mr-1 mb-1" :disabled="!destination" @click="$emit('browse')"><i class="bi bi-folder2-open" aria-hidden="true"></i> 浏览实际目录</button>
      <button type="button" class="btn btn-sm btn-outline-secondary mr-1 mb-1" :disabled="!destination || destination.effective_save_path === '/'" @click="$emit('rename')">批量命名</button>
      <button type="button" class="btn btn-sm btn-outline-danger mb-1" :disabled="!destination || destination.effective_save_path === '/'" @click="$emit('reset')">重置实际目录</button>
    </div>
  </div>
</template>
