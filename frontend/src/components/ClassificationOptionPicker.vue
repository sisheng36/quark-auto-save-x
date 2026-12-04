<script>
export default {
  props: {
    label: { type: String, required: true },
    options: { type: Array, required: true },
    values: { type: Array, required: true },
    codeHint: { type: String, required: true },
    parseCode: { type: Function, required: true }
  },
  emits: ['change'],
  data() {
    return { code: '', invalidCode: false };
  },
  computed: {
    unselectedOptions() {
      return this.options.filter(option => !this.values.includes(option.value));
    }
  },
  methods: {
    optionText(value) {
      return this.options.find(option => option.value === value)?.text || String(value);
    },
    add(value) {
      if (!this.values.includes(value)) this.$emit('change', [...this.values, value]);
    },
    choose(event) {
      const raw = event.target.value;
      if (raw) this.add(this.parseCode(raw));
      event.target.value = '';
    },
    addCode() {
      const value = this.parseCode(this.code);
      this.invalidCode = value === null;
      if (this.invalidCode) return;
      this.add(value);
      this.code = '';
    }
  }
};
</script>

<template>
  <fieldset class="task-field mb-0">
    <legend class="col-form-label">{{ label }}</legend>
    <div class="filter-select">
      <div class="filter-select-field">
        <select class="filter-select-native" :aria-label="label" @change="choose">
          <option value="">添加{{ label }}</option>
          <option v-for="option in unselectedOptions" :key="option.value" :value="option.value">{{ option.text }}</option>
        </select>
        <i class="bi bi-chevron-down filter-select-arrow" aria-hidden="true"></i>
      </div>
    </div>
    <div class="input-group input-group-sm mt-1">
      <input v-model="code" type="text" class="form-control" :class="{ 'is-invalid': invalidCode }"
             :aria-label="label + '代码'" :aria-invalid="invalidCode || undefined" :placeholder="codeHint"
             @input="invalidCode = false" @keydown.enter.prevent="addCode">
      <div class="input-group-append">
        <button type="button" class="btn btn-outline-secondary" :aria-label="'添加' + label + '代码'" :disabled="!code.trim()" @click="addCode">添加</button>
      </div>
    </div>
    <small v-if="invalidCode" class="text-danger d-block mt-1" role="status">请输入有效的代码</small>
    <div v-if="values.length" class="selected-options mt-2">
      <button v-for="value in values" :key="value" type="button" class="btn btn-outline-secondary btn-sm"
              :aria-label="'移除' + optionText(value)" @click="$emit('change', values.filter(item => item !== value))">
        <span>{{ optionText(value) }}</span><i class="bi bi-x-lg" aria-hidden="true"></i>
      </button>
    </div>
  </fieldset>
</template>

<style scoped>
.selected-options {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.selected-options > .btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  text-align: left;
  overflow-wrap: anywhere;
}

.selected-options > .btn span {
  min-width: 0;
}
</style>
