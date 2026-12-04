<script>
import ClassificationOptionPicker from './ClassificationOptionPicker.vue';
import FilterSelect from './FilterSelect.vue';

const COUNTRY_CODES = 'AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW';
const commonCountries = ['CN', 'HK', 'MO', 'TW', 'US', 'JP', 'KR', 'GB', 'FR', 'DE', 'IT', 'ES', 'IN', 'TH', 'SG'];
const regionNames = typeof Intl.DisplayNames === 'function' ? new Intl.DisplayNames(['zh-CN'], { type: 'region' }) : null;
const locales = { CN: '中国大陆', HK: '中国香港', MO: '中国澳门', TW: '中国台湾' };
const countries = [...commonCountries, ...COUNTRY_CODES.split(' ').filter(code => !commonCountries.includes(code))]
  .map(value => ({ value, text: (locales[value] || regionNames?.of(value) || value) + ' (' + value + ')' }));
const languages = Object.entries({
  zh: '中文', cmn: '普通话', cn: '粤语', en: '英语', ja: '日语', ko: '韩语',
  fr: '法语', de: '德语', es: '西班牙语', it: '意大利语', pt: '葡萄牙语', ru: '俄语',
  hi: '印地语', ta: '泰米尔语', te: '泰卢固语', th: '泰语', vi: '越南语', id: '印度尼西亚语',
  ms: '马来语', tl: '他加禄语', fil: '菲律宾语', ar: '阿拉伯语', fa: '波斯语', tr: '土耳其语',
  sv: '瑞典语', da: '丹麦语', no: '挪威语', fi: '芬兰语', nl: '荷兰语', pl: '波兰语', uk: '乌克兰语'
}).map(([value, label]) => ({ value, text: label + ' (' + value + ')' }));
const genres = [
  [28, '动作'], [12, '冒险'], [16, '动画'], [35, '喜剧'], [80, '犯罪'], [99, '纪录'], [18, '剧情'],
  [10751, '家庭'], [14, '奇幻'], [36, '历史'], [27, '恐怖'], [10402, '音乐'], [9648, '悬疑'],
  [10749, '爱情'], [878, '科幻'], [10770, '电视电影'], [53, '惊悚'], [10752, '战争'], [37, '西部'],
  [10759, '动作与冒险'], [10762, '儿童'], [10763, '新闻'], [10764, '真人秀'], [10765, '科幻与奇幻'],
  [10766, '肥皂剧'], [10767, '脱口秀'], [10768, '战争与政治']
].map(([value, label]) => ({ value, text: label + ' (' + value + ')' }));
const mediaTypes = [
  { value: 'all', text: '全部' }, { value: 'movie', text: '电影' }, { value: 'tv', text: '剧集' }
];
const matchModes = [
  { value: 'and', text: '满足每组条件' }, { value: 'or', text: '满足任意一组' }
];
let fallbackId = 0;

export default {
  components: { ClassificationOptionPicker, FilterSelect },
  props: { modelValue: { type: Object, required: true } },
  emits: ['update:modelValue'],
  data() {
    return { countries, languages, genres, mediaTypes, matchModes, newRuleId: null };
  },
  methods: {
    parseCountry(value) {
      const code = value.trim().toUpperCase();
      return /^[A-Z]{2}$/.test(code) ? code : null;
    },
    parseLanguage(value) {
      const code = value.trim().toLowerCase();
      if (code === 'yue') return 'cn';
      return /^[a-z]{2,3}$/.test(code) ? code : null;
    },
    parseGenre(value) {
      const text = value.trim();
      const id = Number(text);
      return /^\d+$/.test(text) && Number.isSafeInteger(id) && id > 0 ? id : null;
    },
    setRules(rules) {
      this.$emit('update:modelValue', { ...this.modelValue, rules });
    },
    addRule() {
      const id = globalThis.crypto?.randomUUID?.() || 'rule-' + Date.now() + '-' + (++fallbackId);
      this.newRuleId = id;
      this.setRules([...this.modelValue.rules, {
        id, name: '', enabled: true, priority: 0, media_type: 'all', match_mode: 'and', countries: [], languages: [], genres: []
      }]);
    },
    updateRule(index, field, value) {
      const rules = this.modelValue.rules.slice();
      rules[index] = { ...rules[index], [field]: value };
      this.setRules(rules);
    },
    removeRule(index) {
      this.setRules(this.modelValue.rules.filter((_, i) => i !== index));
    },
    moveRule(index, delta) {
      const target = index + delta;
      const rules = this.modelValue.rules.slice();
      if (target < 0 || target >= rules.length) return;
      [rules[index], rules[target]] = [rules[target], rules[index]];
      this.setRules(rules);
    },
    needsCriteria(rule) {
      return rule.media_type === 'all' && !rule.countries.length && !rule.languages.length && !rule.genres.length;
    }
  }
};
</script>

<template>
  <section class="transfer-classification-settings" aria-labelledby="transferClassificationTitle">
    <div class="settings-header mb-2">
      <h3 id="transferClassificationTitle" class="h6 mb-0">夸克转存 TMDB 分类</h3>
      <div class="form-check">
        <input id="transferClassificationEnabled" type="checkbox" class="form-check-input"
               :checked="modelValue.enabled" @change="$emit('update:modelValue', { ...modelValue, enabled: $event.target.checked })">
        <label for="transferClassificationEnabled" class="form-check-label">启用自动分类</label>
      </div>
    </div>
    <p class="small text-muted mb-2">按 TMDB 信息匹配规则，首条匹配的规则名称用作分类目录。优先级数值越小越先匹配，同级按列表顺序。</p>
    <p class="small text-muted mb-3">更改原保存路径可解除目录锁定，旧文件仍留在原处。</p>

    <p v-if="!modelValue.rules.length" class="small text-muted mb-2">尚未配置分类规则</p>
    <div v-else class="rule-list mb-2">
      <details v-for="(rule, index) in modelValue.rules" :key="rule.id" class="classification-rule" :open="newRuleId === rule.id || undefined">
        <summary class="rule-toggle">
          <i class="bi bi-chevron-right" aria-hidden="true"></i>
          <span class="rule-name">{{ rule.name || '新规则' }}</span>
          <span class="badge" :class="rule.enabled ? 'badge-light' : 'badge-secondary'">{{ rule.enabled ? '启用' : '停用' }}</span>
          <span class="text-muted small">优先级 {{ rule.priority }}</span>
        </summary>
        <div class="rule-editor">
          <div class="settings-header mb-3">
            <label class="form-check mb-0">
              <input class="form-check-input" type="checkbox" :checked="rule.enabled" @change="updateRule(index, 'enabled', $event.target.checked)">
              启用此规则
            </label>
            <div class="btn-group btn-group-sm" role="group" aria-label="调整规则顺序或删除">
              <button type="button" class="btn btn-outline-secondary" :disabled="index === 0" @click="moveRule(index, -1)" title="上移" aria-label="上移"><i class="bi bi-arrow-up" aria-hidden="true"></i></button>
              <button type="button" class="btn btn-outline-secondary" :disabled="index + 1 === modelValue.rules.length" @click="moveRule(index, 1)" title="下移" aria-label="下移"><i class="bi bi-arrow-down" aria-hidden="true"></i></button>
              <button type="button" class="btn btn-outline-danger text-danger" @click="removeRule(index)"><i class="bi bi-trash3 mr-1" aria-hidden="true"></i>删除</button>
            </div>
          </div>
          <div class="form-row mb-2">
            <label class="task-field col-sm-8 col-lg-4 mb-2">
              <span class="col-form-label">规则名称 / 分类目录</span>
              <input class="form-control" type="text" placeholder="例如：华语剧集" :value="rule.name" @input="updateRule(index, 'name', $event.target.value)">
            </label>
            <label class="task-field col-sm-4 col-lg-2 mb-2">
              <span class="col-form-label">优先级</span>
              <input class="form-control" type="number" step="1" :value="rule.priority" @input="updateRule(index, 'priority', $event.target.value === '' ? '' : $event.target.valueAsNumber)">
            </label>
            <label class="task-field col-sm-6 col-lg-3 mb-2">
              <span class="col-form-label">媒体类型</span>
              <FilterSelect :options="mediaTypes" :model-value="rule.media_type" @update:model-value="updateRule(index, 'media_type', $event)" />
            </label>
            <label class="task-field col-sm-6 col-lg-3 mb-2">
              <span class="col-form-label">条件组合</span>
              <FilterSelect :options="matchModes" :model-value="rule.match_mode" @update:model-value="updateRule(index, 'match_mode', $event)" />
            </label>
          </div>
          <div class="rule-conditions mb-2">
            <ClassificationOptionPicker label="国家 / 地区" :values="rule.countries" :options="countries" :parse-code="parseCountry" code-hint="ISO 代码，例如 CN" @change="updateRule(index, 'countries', $event)" />
            <ClassificationOptionPicker label="原始语言" :values="rule.languages" :options="languages" :parse-code="parseLanguage" code-hint="TMDB 代码，例如 zh" @change="updateRule(index, 'languages', $event)" />
            <ClassificationOptionPicker label="类型 / 风格" :values="rule.genres" :options="genres" :parse-code="parseGenre" code-hint="TMDB 类型 ID，例如 16" @change="updateRule(index, 'genres', $event)" />
          </div>
          <small :class="needsCriteria(rule) ? 'text-danger' : 'text-muted'">{{ needsCriteria(rule) ? '媒体类型为全部时，至少填写一组条件。' : '每组可填多个值，匹配组内任意一项即可。' }}</small>
        </div>
      </details>
    </div>
    <button type="button" class="btn btn-outline-primary btn-sm" @click="addRule"><i class="bi bi-plus-lg mr-1" aria-hidden="true"></i>添加规则</button>
  </section>
</template>

<style scoped>
.settings-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
}

.rule-list {
  border-top: 1px solid var(--glass-border);
}

.classification-rule {
  border-bottom: 1px solid var(--glass-border);
}

.rule-toggle {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 8px;
  padding: 8px;
  border-radius: var(--control-radius-sm);
  cursor: pointer;
  list-style: none;
}

.rule-toggle::-webkit-details-marker {
  display: none;
}

.rule-toggle:hover {
  background-color: var(--glass-bg);
}

.rule-toggle > i {
  color: var(--text-secondary);
  font-size: var(--control-font-size-sm);
}

.classification-rule[open] > .rule-toggle > i {
  transform: rotate(90deg);
}

.rule-name {
  flex: 1 1 8rem;
  min-width: 0;
  font-size: var(--control-font-size);
  font-weight: 500;
  overflow-wrap: anywhere;
}

.rule-editor {
  padding: 8px 8px 12px;
}

.rule-conditions {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr));
  gap: 12px;
}
</style>
