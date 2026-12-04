export const transferDestinationReasons = Object.freeze({
  matched: '命中分类规则',
  no_match: '未命中分类规则，使用原保存路径',
  no_root: '无法推断分类根目录，使用原保存路径',
  no_tmdb_key: '未配置 TMDB 密钥，使用原保存路径',
  ambiguous_tmdb: 'TMDB 匹配有多个候选，使用原保存路径',
  tmdb_unavailable: 'TMDB 暂不可用，使用原保存路径',
  unidentified: '未能识别影视信息，使用原保存路径',
  disabled: '全局分类已关闭',
  fixed: '此任务固定使用原保存路径',
  existing_content: '原保存路径已有文件，继续使用原目录',
  existing_records: '原保存路径已有转存记录，继续使用原目录'
});

export function normalizeTaskPath(path) {
  const value = String(path ?? '').trim().replace(/\\/g, '/').replace(/\/+/g, '/');
  if (!value) return '';
  return '/' + value.replace(/^\/+|\/+$/g, '');
}

export function taskIdentity(task, path = task?.savepath ?? task?.save_path) {
  const name = String(task?.taskname || task?.task_name || '').trim();
  const originalPath = normalizeTaskPath(path);
  return name && originalPath ? JSON.stringify([name, originalPath]) : '';
}

// Use canonical policy for server comparisons and the raw path to detect edits in the form.
export function taskTransferPolicy(task) {
  const classification = task?.transfer_classification;
  return JSON.stringify([classification?.mode === 'fixed' ? 'fixed' : 'auto', normalizeTaskPath(classification?.root)]);
}

export function taskTransferInputs(task) {
  return JSON.stringify([taskIdentity(task), task?.savepath ?? task?.save_path ?? '', taskTransferPolicy(task)]);
}

function classificationPathParts(path) {
  if (typeof path !== 'string' || /[\\\p{Cc}\p{Cf}\p{Cs}]/u.test(path)) return null;
  const text = path.trim();
  if (text === '/') return [];
  const parts = text.replace(/^\//, '').replace(/\/$/, '').split('/');
  return parts.every(part => {
    const compatible = part.normalize('NFKC').trim();
    return compatible && compatible !== '.' && compatible !== '..' && !/[\/\\]/.test(compatible);
  }) ? parts : null;
}

export function isValidClassificationRoot(root, savepath) {
  if (root == null) return true;
  if (typeof root !== 'string' || /[\p{Cc}\p{Cf}\p{Cs}]/u.test(root)) return false;
  if (!root.trim()) return true;
  const base = classificationPathParts(root);
  const original = classificationPathParts(savepath);
  if (!base || !original || base.length > original.length) return false;
  if (base.some(part => /年份|季数|目录前缀|[{}]|\[\]/.test(part))) return false;
  return base.every((part, index) => part === original[index]);
}
export function taskForWrite(task) {
  const copy = { ...task };
  delete copy.transfer_destination;
  delete copy.__originalIndex;
  return copy;
}

export function makeDefaultTransferClassification() {
  return { enabled: false, rules: [] };
}
