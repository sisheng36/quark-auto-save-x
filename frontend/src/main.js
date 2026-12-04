import { createApp } from 'vue/dist/vue.esm-bundler.js';
import App, { setupApp } from './app.js';
import FilterSelect from './components/FilterSelect.vue';
import TransferClassificationSettings from './components/TransferClassificationSettings.vue';
import TransferClassificationTask from './components/TransferClassificationTask.vue';
import TaskDestinationBrowser from './components/TaskDestinationBrowser.vue';
import TransferOrganize from './components/TransferOrganize.vue';
import LibraryTransferOrganize from './components/LibraryTransferOrganize.vue';
import LibraryBatchOrganize from './components/LibraryBatchOrganize.vue';
import './fileOrganize.css';

const app = createApp(App);
// 压缩模板编译产物中的空白文本节点，减少首次挂载时的 DOM 创建量
app.config.compilerOptions.whitespace = 'condense';
app.component('filter-select', FilterSelect);
app.component('transfer-classification-settings', TransferClassificationSettings);
app.component('transfer-classification-task', TransferClassificationTask);
app.component('task-destination-browser', TaskDestinationBrowser);
app.component('transfer-organize', TransferOrganize);
app.component('library-transfer-organize', LibraryTransferOrganize);
app.component('library-batch-organize', LibraryBatchOrganize);
setupApp(app);
const instance = app.mount('#app');
// 暴露实例便于调试与自动化测试
window.__QAS_APP__ = instance;
