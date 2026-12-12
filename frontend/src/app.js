  import { resolveShareurl, formatSuggestionShareId as formatShareIdFromUrl } from './shareurl.js';
  import { collectFailedTaskNames, taskDisplayName } from './taskShareBan.js';
  import { initPwa, installApp, applyUpdate, clearRuntimeCaches, dismissInstallHint } from './pwa.js';
  import { initSidebarDrawer } from './sidebarDrawer.js';
  import { isValidClassificationRoot, makeDefaultTransferClassification, normalizeTaskPath, taskForWrite, taskIdentity, taskTransferInputs, taskTransferPolicy } from './components/transferClassification.js';

  // 拼音工具函数：将中文转为拼音（小写），用于排序比较。
  // 排序比较器会反复调用，因此按任务名缓存转换结果，避免 O(n log n) 次全量转拼音。
  const _pinyinCache = new Map();
  function toPinyin(name) {
    const key = name == null ? '' : String(name);
    if (_pinyinCache.has(key)) return _pinyinCache.get(key);
    let result;
    try {
      result = pinyinPro.pinyin(key, { toneType: 'none', type: 'string' }).toLowerCase();
    } catch (e) {
      result = key.toLowerCase();
    }
    if (_pinyinCache.size > 20000) _pinyinCache.clear(); // 防御性上限，避免长会话内存膨胀
    _pinyinCache.set(key, result);
    return result;
  }

  // 文件排序键缓存：同一文件对象在排序比较器中复用解析结果，
  // 将 O(n log n) 次文件名解析降为 O(n) 次（文件对象被替换时由 GC 回收）。
  const _fileSortKeyCache = new WeakMap();
  function getFileSortKey(item) {
    let key = _fileSortKeyCache.get(item);
    if (!key) {
      key = sortFileByName(item);
      _fileSortKeyCache.set(item, key);
    }
    return key;
  }
  // 运行日志行 HTML 缓存：同一行对象只在内容或移动端状态变化时重新生成
  const _runtimeLogHtmlCache = new WeakMap();
  // 运行日志行小写文本缓存：关键词筛选每次轮询都要全量扫描，
  // 增量合并复用行对象引用后可直接命中，避免每 5 秒重复 toLowerCase 数千行
  const _runtimeLogLowerTextCache = new WeakMap();
  // 任务块解析结果缓存：按 runtimeLogs 数组引用 + 长度缓存，
  // 避免每次筛选（以及每次轮询后的重算）都重扫全量日志
  const _runtimeLogTaskBlocksCache = new WeakMap();

  function emptyOverviewTaskStats() {
    return {
      tvCount: 0, animeCount: 0, documentaryCount: 0, varietyCount: 0,
      movieCount: 0, otherCount: 0, ongoingCount: 0, todayCount: 0, failedCount: 0,
      errorCount: 0,
      statusCompleted: 0, statusAiring: 0, statusFinale: 0, statusEnded: 0,
      statusUnmatched: 0
    };
  }
  function mapOverviewTaskStats(data) {
    const d = data || {};
    return {
      tvCount: d.tv_count || 0,
      animeCount: d.anime_count || 0,
      documentaryCount: d.documentary_count || 0,
      varietyCount: d.variety_count || 0,
      movieCount: d.movie_count || 0,
      otherCount: d.other_count || 0,
      ongoingCount: d.ongoing_count || 0,
      todayCount: d.today_count || 0,
      failedCount: d.failed_count || 0,
      errorCount: d.error_count || 0,
      statusCompleted: d.status_completed || 0,
      statusAiring: d.status_airing || 0,
      statusFinale: d.status_finale || 0,
      statusEnded: d.status_ended || 0,
      statusUnmatched: d.status_unmatched || 0
    };
  }

  // 溢出检测指令工厂：根据 getListFn 获取目标列表，避免三个指令大量重复代码。
  // 检测统一推迟到下一帧批量执行：scrollWidth/clientWidth 属于强制同步布局，
  // 若在每个元素的每次渲染中读取，会造成大量 reflow。批量后仅触发一次布局。
  let _overflowCheckQueue = [];
  let _overflowSeen = new WeakMap();
  let _overflowCheckScheduled = false;
  function flushOverflowChecks() {
    _overflowCheckScheduled = false;
    const batch = _overflowCheckQueue;
    _overflowCheckQueue = [];
    _overflowSeen = new WeakMap();
    for (let i = 0; i < batch.length; i++) {
      const item = batch[i];
      try {
        if (!item.el || !item.el.isConnected) continue;
        const isOverflowing = item.el.scrollWidth > item.el.clientWidth;
        const list = item.list;
        const record = list && list[item.index];
        if (!record) continue;
        if (!record._isOverflowing) record._isOverflowing = {};
        // 值未变化时不写入，避免每次渲染都触发无意义的响应式更新
        if (record._isOverflowing[item.field] !== isOverflowing) {
          record._isOverflowing[item.field] = isOverflowing;
        }
      } catch (e) {}
    }
  }
  function createOverflowDirective(getListFn) {
    function checkOverflow(el, binding) {
      if (!binding.value) return;
      const indexAndField = binding.value.split('|');
      const index = parseInt(indexAndField[0]);
      const field = indexAndField[1];
      const list = getListFn(binding.instance);
      // 同一元素同一字段在本次批量内只入队一次
      let fields = _overflowSeen.get(el);
      if (!fields) {
        fields = new Set();
        _overflowSeen.set(el, fields);
      }
      if (fields.has(field)) return;
      fields.add(field);
      _overflowCheckQueue.push({ el, index, field, list });
      if (!_overflowCheckScheduled) {
        _overflowCheckScheduled = true;
        if (typeof requestAnimationFrame === 'function') {
          requestAnimationFrame(flushOverflowChecks);
        } else {
          setTimeout(flushOverflowChecks, 0);
        }
      }
    }
    return {
      mounted: checkOverflow,
      updated: checkOverflow
    };
  }

  // 在应用实例上注册自定义指令（Vue 3 不再支持全局 Vue.directive）
  export function setupApp(app) {
    app.directive('check-overflow', createOverflowDirective(ctx => ctx.filteredHistoryRecords));
    app.directive('check-file-overflow', createOverflowDirective(ctx => ctx.fileManager.fileList));
    app.directive('check-modal-overflow', createOverflowDirective(ctx => ctx.fileSelect.fileList));
  }

  // 文件扩展名 -> 图标映射表（O(1) 查找，替代重复的 Array.includes）
  const _FILE_ICON_MAP = new Map([
    ['mp4','bi-file-earmark-play'],['mkv','bi-file-earmark-play'],['avi','bi-file-earmark-play'],
    ['mov','bi-file-earmark-play'],['rmvb','bi-file-earmark-play'],['flv','bi-file-earmark-play'],
    ['wmv','bi-file-earmark-play'],['m4v','bi-file-earmark-play'],['ts','bi-file-earmark-play'],
    ['webm','bi-file-earmark-play'],['3gp','bi-file-earmark-play'],['f4v','bi-file-earmark-play'],
    ['mp3','bi-file-earmark-music'],['wav','bi-file-earmark-music'],['flac','bi-file-earmark-music'],
    ['aac','bi-file-earmark-music'],['ogg','bi-file-earmark-music'],['m4a','bi-file-earmark-music'],
    ['wma','bi-file-earmark-music'],['ape','bi-file-earmark-music'],['ac3','bi-file-earmark-music'],
    ['dts','bi-file-earmark-music'],
    ['jpg','bi-file-earmark-image'],['jpeg','bi-file-earmark-image'],['png','bi-file-earmark-image'],
    ['gif','bi-file-earmark-image'],['bmp','bi-file-earmark-image'],['webp','bi-file-earmark-image'],
    ['tiff','bi-file-earmark-image'],['svg','bi-file-earmark-image'],['ico','bi-file-earmark-image'],
    ['raw','bi-file-earmark-image'],
    ['txt','bi-file-earmark-text'],['md','bi-file-earmark-text'],['rtf','bi-file-earmark-text'],
    ['log','bi-file-earmark-text'],['ini','bi-file-earmark-text'],['cfg','bi-file-earmark-text'],
    ['conf','bi-file-earmark-text'],['lrc','bi-file-earmark-text'],['srt','bi-file-earmark-text'],
    ['ass','bi-file-earmark-text'],['ssa','bi-file-earmark-text'],['vtt','bi-file-earmark-text'],
    ['sup','bi-file-earmark-text'],['odt','bi-file-earmark-richtext'],
    ['zip','bi-file-earmark-zip'],['rar','bi-file-earmark-zip'],['7z','bi-file-earmark-zip'],
    ['tar','bi-file-earmark-zip'],['gz','bi-file-earmark-zip'],['bz2','bi-file-earmark-zip'],
    ['xz','bi-file-earmark-zip'],['lzma','bi-file-earmark-zip'],['cab','bi-file-earmark-zip'],
    ['iso','bi-file-earmark-zip'],
    ['ttf','bi-file-earmark-font'],['otf','bi-file-earmark-font'],['woff','bi-file-earmark-font'],
    ['woff2','bi-file-earmark-font'],['eot','bi-file-earmark-font'],
    ['js','bi-file-earmark-code'],['html','bi-file-earmark-code'],['css','bi-file-earmark-code'],
    ['py','bi-file-earmark-code'],['java','bi-file-earmark-code'],['c','bi-file-earmark-code'],
    ['cpp','bi-file-earmark-code'],['php','bi-file-earmark-code'],['go','bi-file-earmark-code'],
    ['json','bi-file-earmark-code'],['xml','bi-file-earmark-code'],['yml','bi-file-earmark-code'],
    ['yaml','bi-file-earmark-code'],['sql','bi-file-earmark-code'],['sh','bi-file-earmark-code'],
    ['bat','bi-file-earmark-code'],['ps1','bi-file-earmark-code'],['rb','bi-file-earmark-code'],
    ['swift','bi-file-earmark-code'],['kt','bi-file-earmark-code'],['ts','bi-file-earmark-code'],
    ['jsx','bi-file-earmark-code'],['tsx','bi-file-earmark-code'],['vue','bi-file-earmark-code'],
    ['scss','bi-file-earmark-code'],['sass','bi-file-earmark-code'],['less','bi-file-earmark-code'],
    ['pdf','bi-file-earmark-pdf'],
    ['doc','bi-file-earmark-word'],['docx','bi-file-earmark-word'],
    ['xls','bi-file-earmark-excel'],['xlsx','bi-file-earmark-excel'],['csv','bi-file-earmark-excel'],
    ['ppt','bi-file-earmark-ppt'],['pptx','bi-file-earmark-ppt'],
    ['dcm','bi-file-earmark-medical'],['dicom','bi-file-earmark-medical'],['hl7','bi-file-earmark-medical']
  ]);

  // 共享压缩文件扩展名集合（getFileIconClass 和 isArchiveFile 复用）
  const _ARCHIVE_EXTS = new Set(['zip','rar','7z','tar','gz','bz2','xz','lzma','cab','iso']);

  // 根据文件扩展名获取对应的Bootstrap图标类名（O(1) Map 查找）
  function getFileIconClass(fileName, isDir = false) {
    if (isDir) return 'bi-folder-fill';
    const ext = fileName.toLowerCase().split('.').pop();
    return _FILE_ICON_MAP.get(ext) || 'bi-file-earmark';
  }

  // 判断是否为压缩文件（共享 _ARCHIVE_EXTS 集合）
  function isArchiveFile(fileName) {
    if (!fileName) return false;
    const lowerName = fileName.toLowerCase();
    if (lowerName.endsWith('.tar.gz') || lowerName.endsWith('.tar.bz2')) return true;
    return _ARCHIVE_EXTS.has(lowerName.split('.').pop());
  }

  // 添加中文数字转阿拉伯数字的函数
  function chineseToArabic(chinese) {
    if (!chinese) {
      return null;
    }
    
    // 数字映射
    const digitMap = {
      '零': 0, '一': 1, '二': 2, '三': 3, '四': 4, 
      '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, 
      '两': 2
    };
    
    // 单位映射
    const unitMap = {
      '十': 10, 
      '百': 100, 
      '千': 1000, 
      '万': 10000
    };
    
    // 如果是单个字符，直接返回对应数字
    if (chinese.length === 1) {
      if (chinese === '十') return 10;
      return digitMap[chinese];
    }
    
    let result = 0;
    let section = 0;
    let number = 0;
    
    // 从左向右处理
    for (let i = 0; i < chinese.length; i++) {
      const char = chinese[i];
      
      if (char in digitMap) {
        number = digitMap[char];
      } else if (char in unitMap) {
        const unit = unitMap[char];
        // 如果前面没有数字，默认为1，例如"十"表示1*10=10
        section += (number || 1) * unit;
        number = 0;
        
        // 如果是万级单位，累加到结果并重置section
        if (unit === 10000) {
          result += section;
          section = 0;
        }
      } else {
        // 非法字符
        return null;
      }
    }
    
    // 加上最后的数字和小节
    result += section + number;
    
    return result;
  }
  
export default {
      data() {
        return {
        version: (window.__QAS_CONFIG__ && window.__QAS_CONFIG__.version) || "",
        versionTips: "",
        plugin_flags: (window.__QAS_CONFIG__ && window.__QAS_CONFIG__.plugin_flags) || "",
        // PWA 状态：安装提示 / iOS 添加到主屏幕提示 / 离线提示 / 版本更新提示
        pwa: {
          canInstall: false,
          isIOS: false,
          isStandalone: false,
          isOnline: true,
          updateReady: false,
          showInstallHint: false,
          showIosHint: false,
          showOffline: false,
          showUpdate: false
        },
        weekdays: ['周一', '周二', '周三', '周四', '周五', '周六', '周日'],
        // 全局缓存穿透时间戳（兜底）
        imageCacheBustTick: 0,
        // 按节目维度的缓存穿透时间戳
        imageCacheBustById: {},       // { [tmdb_id:number]: number }
        imageCacheBustByShowName: {}, // { [show_name:string]: number }
        sidebarCollapsed: false,
        isLightTheme: document.documentElement.classList.contains('theme-light'),
        // 拼音库是否已后台加载完成：加载完成后相关排序会自动重算
        pinyinReady: false,
        showCloudSaverPassword: false,
        showWebuiPassword: false,
        pageWidthMode: 'wide', // 页面宽度模式：narrow, medium, wide
        pluginDisplayAliases: {
          alist: 'AList',
          alist_strm: 'AList Strm',
          alist_strm_gen: 'AList Strm Gen',
          aria2: 'Aria2',
          emby: 'Emby',
          feiniu: '飞牛影视',
          plex: 'Plex'
        },
        configHasLoaded: false,
        formData: {
          cookie: [],
          push_config: {},
          push_notify_type: 'full',
          media_servers: {},
          tasklist: [],
          magic_regex: {},
          episode_patterns: [],
          tv_show_keywords: [],
          task_settings: {
            transfer_classification: makeDefaultTransferClassification(),
            movie_save_path: "电影目录前缀/片名 (年份)",
            tv_save_path: "剧集目录前缀/剧名 (年份)/剧名 - S季数",
            anime_save_path: "动画目录前缀/剧名 (年份)/剧名 - S季数",
            variety_save_path: "综艺目录前缀/剧名 (年份)/剧名 - S季数",
            documentary_save_path: "纪录片目录前缀/剧名 (年份)/剧名 - S季数",
            movie_naming_pattern: "^(.*)\\.([^.]+)",
            movie_naming_replace: "片名 (年份).\\2",
            tv_naming_rule: "剧名 - S季数E[]",
            tv_ignore_extension: true,
            subtitle_naming_rule: "zh",
            subtitle_add_language_code: false,
            search_preferred_sharers: "",
            search_blocked_sharers: "",
            filterwords: ""
          },
          source: {
            cloudsaver: {
              server: "",
              username: "",
              password: "",
              token: ""
            },
            pansou: {
              server: "https://so.252035.xyz"
            }
          },
          webui: {
            username: "",
            password: ""
          },
          button_display: {
            run_task: "always",
            delete_task: "always",
            refresh_plex: "always",
            refresh_alist: "always",
            season_counts: "always",
            latest_update_date: "always",
            task_progress: "always",
            show_status: "always",
            latest_transfer_file: "always",
            today_update_indicator: "always"
          },
          poster_language: "zh-CN",
          trakt: {
            client_id: ""
          },
          calendar_timezone_mode: "original",
          // 显示顺序（可拖拽修改）：按钮 + 信息
          button_display_order: [
            "refresh_plex",
            "refresh_alist",
            "run_task",
            "delete_task",
            "latest_transfer_file",
            "season_counts",
            "latest_update_date",
            "task_progress",
            "show_status",
            "today_update_indicator"
          ],
          file_performance: {
            api_page_size: 200,
            cache_expire_time: 30,
            discovery_items_count: 30
          },
          performance: {
            // 追剧日历刷新周期（秒），默认6小时（21600秒）
            calendar_refresh_interval_seconds: 21600,
            // 已播出集数刷新时间，24小时制，格式：HH:MM，默认00:00
            aired_refresh_time: "00:00",
            // 运行日志显示范围（天），默认1天
            runtime_log_display_days: 1,
            // Emby 媒体库拉取周期（秒），默认6小时（21600秒）
            emby_library_refresh_interval_seconds: 21600,
            // 飞牛影视媒体库拉取周期（秒），默认6小时（21600秒）
            feiniu_library_refresh_interval_seconds: 21600
          },
          plugin_config_mode: {
            aria2: "independent",
            alist_strm_gen: "independent",
            emby: "independent"
          },
          global_plugin_config: {
            aria2: {
              auto_download: true,
              pause: false,
              auto_delete_quark_files: false
            },
            alist_strm_gen: {
              auto_gen: true
            },
            emby: {
              try_match: true,
              media_id: ""
            }
          },
          tmdb_api_key: "",
          github_token: ""
        },
        userInfoList: [], // 用户信息列表
        accountsDetail: [], // 账号详细信息列表
        newTask: {
          taskname: "",
          shareurl: "",
          savepath: "",
          pattern: "",
          replace: "",
          enddate: "",
          addition: {},
          ignore_extension: false,
          filterwords: "",
          keep_regex: "", // 正则规则：只转存文件名匹配该正则的文件（过滤规则的反向规则）
          runweek: [1, 2, 3, 4, 5, 6, 7],
          sequence_naming: "",
          use_sequence_naming: false,
          episode_naming: "",
          use_episode_naming: false,
          execution_mode: null, // 将在openCreateTaskModal中设置为formData.execution_mode
          auto_extract_archive: "", // 空字符串表示继承全局设置
          episode_start: "", // 集数范围起始（可选，只转存该集及之后）
          episode_end: "" // 集数范围结束（可选，只转存该集及之前）
        },
        run_log: "",
        runtimeLogs: [],
        runtimeLogLoading: false,
        runtimeLogFilters: {
          keyword: '',
          task: '',
          level: ''
        },
        runtimeLogScrollPositionBeforeTaskFilter: null, // 保存应用任务筛选之前的滚动位置
        runtimeLogScrollPositionBeforeLevelFilter: null, // 保存应用级别筛选之前的滚动位置
        runtimeLogScrollPositionBeforeKeywordFilter: null, // 保存应用内容筛选之前的滚动位置
        runtimeLogLevels: ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'],
        runtimeLogPollingTimer: null,
        runtimeLogInitialized: false, // 跟踪运行日志是否已初始化（用于避免首次加载时的闪现）
        // 单次最多渲染的日志行数（硬保险）：筛选在全量上执行，截断只影响最终渲染，
        // 防止数万行日志把主线程卡死
        runtimeLogRenderLimit: 1500,
        // 轮询 in-flight 守卫：慢请求未返回时不再叠加新请求
        _runtimeLogFetching: false,
        // 页面可见性监听器句柄（stopRuntimeLogPolling 需要能清理）
        runtimeLogVisibilityHandler: null,
        taskDirs: [""],
        taskDirSelected: "",
        taskNameFilter: "",
        taskStatusFilter: (() => {
          try {
            return localStorage.getItem('tasklist_status_filter') || '';
          } catch (e) {
            return '';
          }
        })(),
        // 失败任务筛选：总览统计（failed_tasks）是否已加载，加载前不显示 0 以免误导
        overviewShareBanLoaded: false,
        // 本地已修好分享链接的任务名：服务端验链结果要下一个周期才更新，
        // 靠它先压住旧结论，避免运行按钮卡在失效警告态
        shareBanClearedNames: {},
        taskLatestRecords: {}, // 唯一任务名的兼容映射
        taskLatestRecordsByPath: {}, // 按任务保存路径隔离
        taskLatestFilesByPath: {}, // 按任务保存路径隔离
        taskLatestFiles: {}, // 存储每个任务的最近转存文件
        modalLoading: false,
        // 编辑元数据状态
        editMetadata: {
          loading: false,
          visible: false,
          original: {
            task_index: null,
            task_name: '',
            content_type: '',
            tmdb_id: '',
            season_number: ''
          },
          form: {
            task_name: '',
            content_type: '',
            tmdb_id: '',
            season_number: 1
          },
          display: {
            matched_label: '未匹配',
            matched_tmdb_id: '',
            matched_season_number: ''
          },
          hint: ''
        },
        smart_param: {
          index: null,
          // 记录最近一次聚焦的任务上下文（用于判断是否切换到其他任务）
          focusContextKey: null,
          savepath: "",
          origin_savepath: "",
          taskSuggestions: {
            success: false,
            data: []
          },
          showSuggestions: false,
          isSearching: false,
          validating: false,
          validateProgress: {
            total: 0,
            current: 0,
            valid: 0
          },
          searchTimer: null,
          // 新增：搜索会话号用于取消上一次验证/渲染，避免卡死和重复
          searchSessionId: 0,
          // 新增：当前浏览的资源索引，用于连续浏览功能
          currentResourceIndex: -1
        },
        activeTab: 'overview',
        configModified: false,
        transferTaskSnapshots: new WeakMap(),
        transferRefreshId: 0,
        transferRefreshAppliedId: 0,
        taskDestinationBrowser: null,
        // 总览页：按时段变化的问候语（含当前时段 key，用于定时器检测变化）
        overviewGreeting: { text: '', emoji: '', dateText: '', period: '' },
        // 总览页：转存记录统计（今日转存数/大小、累计记录数/大小）
        overviewTransferStats: { today_count: 0, today_size: 0, total_count: 0, total_size: 0 },
        // 总览页：任务看板统计（由 /overview_task_stats 填充，浏览器只展示）
        overviewTaskStats: emptyOverviewTaskStats(),
        overviewShareBanByTaskName: {},
        // 运行期任务错误登记（任务名 -> {message, occurred_at}）：同一任务只有一条，
        // 用来把「执行失败」也算进待处理；不记录失败次数
        overviewErrorByTaskName: {},
        _overviewTaskStatsInflight: {},
        _overviewGreetingTimer: null,
        // 标志：当由后端推送或编辑元数据保存触发的程序性更新时，暂时抑制未保存提示
        suppressConfigModifiedOnce: false,
        fileSelect: {
          index: null,
          shareurl: "",
          stoken: "",
          fileList: [],
          paths: [],
          selectDir: true,
          selectShare: true,
          previewRegex: false,
          sortBy: "updated_at", // 默认排序字段
          sortOrder: "desc", // 默认排序顺序
          selectedFiles: [], // 存储选中的文件ID
          lastSelectedFileIndex: -1, // 记录最后选择的文件索引
          canUndoRename: false,
          renameScopeFileIds: null, // 文件整理预览：仅重命名选中的项目时为 fid 数组，否则为 null 表示全部
          previewFolderId: null, // 文件整理命名预览当前浏览目录（独立于主页面 currentFolder）
          moveMode: false, // 是否为移动文件模式
          moveFileIds: [], // 要移动的文件ID列表
          shareAuthor: '', // 选择需转存的文件夹模态框左下角展示用
          modalType: '' // 文件夹选择框类型：source/target/preview 等；模板禁止读 document
        },
        historyParams: {
          sortBy: "transfer_time",
          order: "desc",
          page_size: 15,
          page: 1
        },
        history: {
          hasLoaded: false, // 标记是否已完成首次加载
          records: [],
          pagination: {}
        },
        historyNameFilter: "",
        historyTaskSelected: "",
        historyStatusFilter: (() => {
          try {
            return localStorage.getItem('history_status_filter') || '';
          } catch (e) {
            return '';
          }
        })(),
        gotoPage: 1,
        // 跳转页码输入框宽度（随内容自适应，最小 32px）
        historyJumpInputWidth: '32px',
        fileManagerJumpInputWidth: '32px',
        allTaskNames: [],
        toastMessage: "",
        floatingActionsExpanded: false,
        selectedRecords: [],
        lastSelectedRecordIndex: -1, // 记录最后选择的记录索引，用于Shift选择
        historyTotalHover: false, // 转存记录左下角「共 x 条记录」悬停状态
        fileManagerTotalHover: false, // 文件整理左下角「共 x 个项目」悬停状态
        fileSelectTotalHover: false, // 保存路径模态框左下角「共 x 个项目」悬停状态
        _lastTaskFilter: "",
        _lastNameFilter: "",
        _lastStatusFilter: "",
        fileManager: {
          hasLoaded: false, // 标记是否已完成首次加载
          // 当前文件夹ID - 根据localStorage和账号索引决定初始目录
          currentFolder: (() => {
            const selectedAccountIndex = parseInt(localStorage.getItem('quarkAutoSave_selectedAccountIndex') || '0');
            return localStorage.getItem(`quarkAutoSave_fileManagerLastFolder_${selectedAccountIndex}`) || 'root';
          })(),
          // 选中的账号索引 - 从localStorage读取，默认为0
          selectedAccountIndex: parseInt(localStorage.getItem('quarkAutoSave_selectedAccountIndex') || '0'),
          // 面包屑导航路径
          paths: [],
          // 文件列表及其加载上下文
          fileList: [],
          listContext: null,
          listRequestId: 0,
          // 总数
          total: 0,
          // 当前页码
          currentPage: 1,
          // 页面大小
          pageSize: 15,
          // 总页数
          totalPages: 1,
          // 排序列 - 从localStorage读取，如果没有则使用默认值
          sortBy: (() => {
            const savedSort = localStorage.getItem('quarkAutoSave_fileManagerSort');
            if (savedSort) {
              try {
                return JSON.parse(savedSort).sortBy || 'file_name';
              } catch (e) {
                return 'file_name';
              }
            }
            return 'file_name';
          })(),
          // 排序方式 - 从localStorage读取，如果没有则使用默认值
          sortOrder: (() => {
            const savedSort = localStorage.getItem('quarkAutoSave_fileManagerSort');
            if (savedSort) {
              try {
                return JSON.parse(savedSort).sortOrder || 'asc';
              } catch (e) {
                return 'asc';
              }
            }
            return 'asc';
          })(),
          // 命名模式
          use_sequence_naming: false,
          use_episode_naming: false,
          // 正则表达式
          pattern: '',
          replace: '',
          // 顺序命名起始序号（仅文件整理页）
          sequence_start: '',
          // 过滤关键词
          filterwords: '',
          // 包含文件夹
          include_folders: false,
          // 选中的文件
          selectedFiles: [],
          // 全选时缓存的项目信息（fid -> { file_name, dir }），用于跨页批量操作
          selectedFilesInfo: {},
          // 上次选中的文件索引
          lastSelectedFileIndex: -1,
          // 跳转到页码
          gotoPage: 1,
          // 云解压相关数据
          extract: {
            showModal: false,
            file: null,
            files: [], // 待解压的压缩文件列表，支持多选批量解压
            extractMode: (() => {
              try {
                return localStorage.getItem('quarkAutoSave_extractMode') || 'keep_structure_keep_archive';
              } catch (e) {
                return 'keep_structure_keep_archive';
              }
            })(),
            targetFolderId: null, // 解压目标文件夹ID，null表示使用压缩文件所在文件夹
            targetFolderPath: '', // 解压目标文件夹路径（用于显示）
            selectExtractFolderMode: false // 是否在选择解压目标文件夹模式
          }
        },
        batchRename: {
          loading: false,
          results: [],
          namingMode: 'regex',
          errors: []
        },
        // 影视发现相关数据
        discovery: {
          hasLoaded: false, // 标记是否已完成首次加载
          isInitialized: false, // 标记是否已初始化，避免页面刷新时闪烁
          error: null,
          items: [],
          searchQuery: '',
          searchType: 'all',
          isSearching: false,
          isSearchOpen: false,
          isSearchMode: false,
          searchRequestId: 0,
          discoveryRequestId: 0,
          selectedMainCategory: localStorage.getItem('discovery_main_category') || 'movie_hot', // 从localStorage读取或默认选中热门电影
          selectedSubCategory: localStorage.getItem('discovery_sub_category') || '全部', // 从localStorage读取或默认选中全部
          mainCategories: [
            { key: 'movie_hot', name: '热门电影' },
            { key: 'movie_latest', name: '最新电影' },
            { key: 'movie_top', name: '豆瓣高分' },
            { key: 'movie_underrated', name: '冷门佳片' },
            { key: 'tv_drama', name: '热门剧集' },
            { key: 'tv_animation', name: '热门动画' },
            { key: 'tv_variety', name: '热门综艺' },
            { key: 'tv_documentary', name: '热门纪录片' }
          ],
          subCategories: {
            movie_hot: [
              { key: '全部', name: '全部' },
              { key: '华语', name: '华语' },
              { key: '欧美', name: '欧美' },
              { key: '日本', name: '日本' },
              { key: '韩国', name: '韩国' }
            ],
            movie_latest: [
              { key: '全部', name: '全部' },
              { key: '华语', name: '华语' },
              { key: '欧美', name: '欧美' },
              { key: '日本', name: '日本' },
              { key: '韩国', name: '韩国' }
            ],
            movie_top: [
              { key: '全部', name: '全部' },
              { key: '华语', name: '华语' },
              { key: '欧美', name: '欧美' },
              { key: '日本', name: '日本' },
              { key: '韩国', name: '韩国' }
            ],
            movie_underrated: [
              { key: '全部', name: '全部' },
              { key: '华语', name: '华语' },
              { key: '欧美', name: '欧美' },
              { key: '日本', name: '日本' },
              { key: '韩国', name: '韩国' }
            ],
            tv_drama: [
              { key: '综合', name: '全部' },
              { key: '国产剧', name: '华语' },
              { key: '欧美剧', name: '欧美' },
              { key: '日剧', name: '日本' },
              { key: '韩剧', name: '韩国' }
            ],
            tv_animation: [
              { key: '动画', name: '全部' }
            ],
            tv_variety: [
              { key: '综合', name: '全部' },
              { key: '国内', name: '国内' },
              { key: '国外', name: '国外' }
            ],
            tv_documentary: [
              { key: '纪录片', name: '全部' }
            ]
          }
        },
        // 媒体库入库状态（影视发现页海报指示灯，Emby / 飞牛影视合并展示）
        mediaStatusMap: {},
        mediaStatusLoaded: false,
        mediaStatusConfigured: { emby: false, feiniu: false },
        mediaStatusErrors: {},
        mediaRefreshing: { emby: false, feiniu: false },
        // 豆瓣侧拿不到 IMDb ID 的条目（用于 tooltip 说明比对依据）
        discoveryImdbMissing: [],
        // 追剧日历相关数据
        calendar: {
          hasLoaded: false,
          error: null,
          tasks: [],
          taskMapByName: {},
          taskMapByIndex: {},
          manageMode: false,
          layoutTick: 0,
          contentTypes: [],
          // 仅用于"已转存"判定的进度映射（来源：/task_latest_info.latest_files）
          progressByTaskName: {},
          progressByShowName: {},
          // 当日更新数据（来源：/api/calendar/today_updates_local）
          todayUpdatesByTaskIdentity: {}, // { [taskIdentity]: true }
          todayUpdatesByTaskName: {}, // 仅用于缺少路径的旧记录
          todayUpdatesByPath: {}, // 仅用于缺少任务名的旧记录
          todayUpdatesByShow: {},     // { [show_name]: Set(keys) }，key: 'S01E02' 或 'D:YYYY-MM-DD'
          // 按 tmdb_id 缓存 content_type，避免为每集重复查询（性能优化）
          contentTypeByTmdbId: {}, // { [tmdb_id]: content_type }
          // 从本地存储读取已选择的类型，默认 all
          selectedType: (localStorage.getItem('calendar_selected_type') || 'all'),
          nameFilter: '',
          taskFilter: '',
          statusFilter: (() => {
            try {
              return localStorage.getItem('calendar_status_filter') || '';
            } catch (e) {
              return '';
            }
          })(),
          taskNames: [],
          viewMode: (localStorage.getItem('calendar_view_mode') === 'month' || localStorage.getItem('calendar_view_mode') === 'poster')
            ? localStorage.getItem('calendar_view_mode')
            : 'poster', // poster 或 month（支持持久化）
          mergeEpisodes: localStorage.getItem('calendar_merge_episodes') === 'true', // 合并集模式（支持持久化）
          currentDate: new Date(),
          weekDates: [],
          monthWeeks: [],
          episodes: [],
          // 选中日期（YYYY-MM-DD），默认今天
          selectedDate: (function(){
            const d = new Date();
            const y = d.getFullYear();
            const m = (d.getMonth()+1).toString().padStart(2,'0');
            const day = d.getDate().toString().padStart(2,'0');
            return `${y}-${m}-${day}`;
          })(),
          // 排序选项（支持持久化）
          sortBy: (() => {
            try {
              const saved = JSON.parse(localStorage.getItem('calendar_sort_options') || '{}');
              return (saved.by === 'name' || saved.by === 'airtime') ? saved.by : 'name';
            } catch (e) {
              return 'name';
            }
          })(),
          sortOrder: (() => {
            try {
              const saved = JSON.parse(localStorage.getItem('calendar_sort_options') || '{}');
              return (saved.order === 'asc' || saved.order === 'desc') ? saved.order : 'asc';
            } catch (e) {
              return 'asc';
            }
          })()
        },
        // 任务列表：类型筛选状态
        tasklist: {
          selectedType: (localStorage.getItem('tasklist_selected_type') || 'all'),
          contentTypes: [],
          // 任务列表视图模式：list 或 poster（默认列表视图，支持持久化）
          viewMode: (localStorage.getItem('tasklist_view_mode') === 'poster') ? 'poster' : 'list',
          // 任务列表数据加载状态
          isLoadingMetadata: false,
          hasLoadedMetadata: false,
          // 多选模式：进入后列表卡片显示复选框，支持批量删除；选择按 taskname 记录，排序/SSE 热更新不影响
          selectMode: false,
          selectedTaskNames: []
        },
        // 任务列表海报加载标记：taskname -> boolean（用于优先显示图片，再渐进显示其他信息）
        tasklistPosterLoaded: {},
        // 任务列表展开状态：排序索引 -> boolean（悬浮卡片点击展开/收起）
        taskExpandState: {},
        // 系统配置：全部展开/收起标记
        allConfigExpanded: false,
        // 系统配置：插件设置当前选中的插件 tab
        pluginConfigTab: '',
        // 系统配置：搜索来源当前选中的来源 tab
        sourceConfigTab: 'cloudsaver',
        // 任务列表排序设置（记忆到localStorage）
        tasklistSort: (() => {
          try {
            const saved = JSON.parse(localStorage.getItem('tasklist_sort_options') || '{}');
            let by = ['index','name','progress','update_time','airtime','subscribe_duration'].includes(saved.by) ? saved.by : 'index';
            const order = (saved.order === 'asc' || saved.order === 'desc') ? saved.order : 'asc';
            // 注意：这里无法检查 TMDB API 配置，会在 mounted 中处理
            return { by, order };
          } catch (e) {
            return { by: 'index', order: 'asc' };
          }
        })(),
        // 日历页面resize监听器
        calendarResizeHandler: null,
        // 日历自动检测更新相关
        calendarAutoWatchTimer: null,
        calendarLatestFilesSignature: '',
        calendarAutoWatchTickRef: null,
        calendarAutoWatchFocusHandler: null,
        calendarAutoWatchVisibilityHandler: null,
        // 任务列表自动检测更新相关
        tasklistAutoWatchTimer: null,
        tasklistLatestFilesSignature: '',
        // 全局 SSE 单例与监听标志
        appSSE: null,
        appSSEInitialized: false,
        calendarSSEListenerAdded: false,
        tasklistSSEListenerAdded: false,
        overviewStatsSSEListenerAdded: false,
        // 待处理统计刷新去抖句柄 / 首次请求失败只自动重试一次
        _overviewStatsRefreshTimer: null,
        _overviewStatsRetried: false,
        // 换链修复后自动重跑的兜底轮询句柄（后端跑完前持续刷新「待处理」）
        _fixedTaskWatchTimer: null,
        // 存放已绑定的事件处理器，便于避免重复绑定
        onCalendarChangedHandler: null,
        onTasklistChangedHandler: null,
        // 兼容旧字段（不再使用独立 SSE 实例）
        tasklistSSE: null,
        calendarSSE: null,
        // 编辑任务：分享者查询请求序号（用于忽略过期响应）
        editTaskShareAuthorReqId: 0,
        editTaskShareAuthorTimer: null,
        editTaskShareAuthorResourceId: null, // 已加载分享者信息的资源 ID（pwd_id）
        // 选择需转存的文件夹模态框：分享者查询请求序号（用于忽略过期响应）
        fileSelectShareAuthorReqId: 0,
        fileSelectShareAuthorResourceId: null, // 已加载分享者信息的资源 ID（pwd_id）
        _taskShareSnapshot: {}, // 配置加载/保存后各任务分享资源快照，用于检测换链
        // 创建任务相关数据
        createTask: {
          loading: false,
          error: null,
          movieData: null, // 存储当前要创建任务的影视作品数据
          isEditMode: false, // 是否为编辑模式
          editTaskIndex: null, // 编辑的任务索引
          shareAuthor: '', // 编辑/任务列表创建模式左下角展示用；创建保存时不参与写入配置
          taskData: {
            taskname: "",
            shareurl: "",
            savepath: "",
            pattern: "",
            replace: "",
            enddate: "",
            addition: {},
            ignore_extension: false,
            filterwords: "",
            keep_regex: "", // 正则规则：只转存文件名匹配该正则的文件（过滤规则的反向规则）
            runweek: [1, 2, 3, 4, 5, 6, 7],
            sequence_naming: "",
            use_sequence_naming: false,
            episode_naming: "",
            use_episode_naming: false,
            update_subdir: "",
            startfid: "",
            episode_start: "", // 集数范围起始（可选，只转存该集及之后）
            episode_end: "", // 集数范围结束（可选，只转存该集及之前）
            shareurl_ban: null
          }
        }
      }},
      computed: {
        episodePatternsText: {
          get() {
            if (!this.formData.episode_patterns) return '';
            return this.formData.episode_patterns.map(p => p.regex || '').join('|');
          },
          set(value) {
            // 支持竖线分割的多个正则表达式
            if (!value || value.trim() === '') {
              this.formData.episode_patterns = [];
              return;
            }
            
            // 按竖线分割并创建多个正则表达式对象
            const patterns = value.split('|').map(p => p.trim()).filter(p => p !== '');
            this.formData.episode_patterns = patterns.map(regex => ({ regex }));
          }
        },
        tvShowKeywordsText: {
          get() {
            if (!this.formData.tv_show_keywords || !Array.isArray(this.formData.tv_show_keywords)) return '';
            return this.formData.tv_show_keywords.join('|');
          },
          set(value) {
            if (!value || value.trim() === '') {
              this.formData.tv_show_keywords = [];
              return;
            }
            const keywords = value.split('|').map(item => item.trim()).filter(item => item !== '');
            this.formData.tv_show_keywords = [...new Set(keywords)];
          }
        },
        // 管理视图：按任务名（拼音）排序并应用顶部筛选
        managementTasksFiltered() {
          void this.pinyinReady; // 依赖拼音库加载状态，就绪后自动重排
          if (!this.calendar.tasks || this.calendar.tasks.length === 0) return [];
          let list = this.calendar.tasks.slice();
          // 顶部筛选：类型
          if (this.calendar.selectedType && this.calendar.selectedType !== 'all') {
            list = list.filter(t => (t.content_type || 'other') === this.calendar.selectedType);
          }
          // 顶部筛选：名称关键词（任务名或剧名）
          if (this.calendar.nameFilter && this.calendar.nameFilter.trim() !== '') {
            const kw = this.calendar.nameFilter.toLowerCase();
            list = list.filter(t => (t.task_name || '').toLowerCase().includes(kw) || (t.show_name || '').toLowerCase().includes(kw));
          }
          // 顶部筛选：任务筛选（精确任务名）
          if (this.calendar.taskFilter && this.calendar.taskFilter.trim() !== '') {
            list = list.filter(t => (t.task_name || '') === this.calendar.taskFilter);
          }
          if (this.calendar.statusFilter && this.calendar.statusFilter.trim() !== '') {
            list = list.filter(t => this.filterTaskByStatus(t, this.calendar.statusFilter));
          }
          // 根据排序选项进行排序
          try {
            const sortBy = this.calendar.sortBy || 'name';
            const sortOrder = this.calendar.sortOrder || 'asc';

            // 播出时间排序：先一次性预计算每个任务的排序键，
            // 避免比较器内 O(n log n) 次调用 getTaskNextAirDateForSort（内部为线性查找）
            let airKeys = null;
            if (sortBy === 'airtime') {
              airKeys = new Map();
              const parseDateKey = (raw) => {
                if (!raw) return null;
                const s = String(raw).trim();
                let m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
                if (m) return parseInt(`${m[1]}${m[2]}${m[3]}`, 10);
                m = s.match(/(\d{1,2})[-/](\d{1,2})/);
                if (m) {
                  const mm = m[1].padStart(2, '0');
                  const dd = m[2].padStart(2, '0');
                  return parseInt(`9999${mm}${dd}`, 10);
                }
                return null;
              };
              const parseTimeMinutes = (raw) => {
                if (!raw) return null;
                const s = String(raw).trim();
                const m = s.match(/([0-2]?\d):([0-5]\d)/);
                if (!m) return null;
                const h = parseInt(m[1], 10);
                const min = parseInt(m[2], 10);
                if (Number.isNaN(h) || Number.isNaN(min)) return null;
                const hh = Math.max(0, Math.min(23, h));
                const mm = Math.max(0, Math.min(59, min));
                return hh * 60 + mm;
              };
              for (let i = 0; i < list.length; i++) {
                const t = list[i];
                const nextAir = this.getTaskNextAirDateForSort(t);
                let date = '';
                let minutes = null;
                if (nextAir) {
                  date = nextAir.date || '';
                  minutes = nextAir.time;
                } else {
                  const airTime = t.local_air_time || (t.calendar_info && t.calendar_info.local_air_time) || '';
                  const timeMatch = airTime ? String(airTime).trim().match(/^([0-2]?\d):([0-5]\d)/) : null;
                  if (timeMatch) minutes = parseInt(timeMatch[1], 10) * 60 + parseInt(timeMatch[2], 10);
                }
                airKeys.set(t, {
                  nameKey: toPinyin(t.task_name || ''),
                  hasDate: !!(date && String(date).trim() !== ''),
                  dateKey: (parseDateKey(date) ?? 0),
                  minutes
                });
              }
            }

            list.sort((a, b) => {
              if (sortBy === 'name') {
                // 匹配的在前，未匹配的在后；同状态按任务名称拼音排序
                const aMatched = !!(a.matched_show_name && a.matched_show_name.trim() !== '');
                const bMatched = !!(b.matched_show_name && b.matched_show_name.trim() !== '');
                if (aMatched !== bMatched) {
                  return aMatched ? -1 : 1;
                }
                const aKey = toPinyin(a.task_name || '');
                const bKey = toPinyin(b.task_name || '');
                if (aKey < bKey) return -1; if (aKey > bKey) return 1; return 0;
              } else if (sortBy === 'airtime') {
                const aInfo = airKeys.get(a);
                const bInfo = airKeys.get(b);
                // 1) 有播出日期的在前（与升降序无关）
                if (aInfo.hasDate !== bInfo.hasDate) {
                  return aInfo.hasDate ? -1 : 1;
                }
                // 2) 主排序：日期
                if (aInfo.hasDate && bInfo.hasDate && aInfo.dateKey !== bInfo.dateKey) {
                  return aInfo.dateKey - bInfo.dateKey;
                }
                // 3) 次排序：时间（同一天或都无日期时；缺少时间的排在当日末尾）
                const aHasTime = aInfo.minutes != null;
                const bHasTime = bInfo.minutes != null;
                if (aHasTime || bHasTime) {
                  const sentinel = 24 * 60 + 1;
                  const aVal = aHasTime ? aInfo.minutes : sentinel;
                  const bVal = bHasTime ? bInfo.minutes : sentinel;
                  const diff = aVal - bVal;
                  if (diff !== 0) return diff;
                }
                // 4) 时间相同或都无时间：回退到任务名称
                if (aInfo.nameKey < bInfo.nameKey) return -1;
                if (aInfo.nameKey > bInfo.nameKey) return 1;
                return 0;
              }
              return 0;
            });

            // 应用升降序
            if (sortOrder === 'desc') {
              list.reverse();
            }
          } catch (e) {
            console.error('内容管理模式排序失败:', e);
          }
          return list;
        },

        // 任务列表：带排序的视图数据（使用计算属性，不修改原始数据）
        sortedTasklist() {
          return this.getSortedTasklist();
        },

        // 任务列表：可见任务集合（用于数量展示）
        tasklistVisibleTasks() {
          try {
            if (!this.shouldShowTasklist) {
              return [];
            }
            const keyword = this.taskNameFilter || '';
            const selectedTaskName = this.taskDirSelected || '';
            return (this.sortedTasklist || []).filter(task => {
              if (!task) return false;
              const taskName = task.taskname || '';
              if (selectedTaskName && taskName !== selectedTaskName) {
                return false;
              }
              if (keyword && !taskName.includes(keyword)) {
                return false;
              }
              if (!this.tasklistFilterByType(task)) {
                return false;
              }
              return this.tasklistFilterByStatus(task);
            });
          } catch (e) {
            return [];
          }
        },

        // 多选模式：当前可见任务是否已全部选中（用于「全选可见/取消全选」按钮文案切换）
        allVisibleTasksSelected() {
          const visible = this.tasklistVisibleTasks;
          if (!visible.length) return false;
          return visible.every(task => this.tasklist.selectedTaskNames.includes(task.taskname || task.task_name));
        },

        // 失败任务筛选：按任务名归集「待处理」任务
        // 口径与总览页「待处理」一致 = 分享失效未完成 ∪ 运行期执行出错且未完成。
        // 两者都按任务名去重，同一任务失败多次仍只算一个（服务端已过滤可恢复错误/已完态）。
        // 注意：必须定义在 computed 块内，且不要与 methods 同名（Vue 3 下 methods 会覆盖 computed）。
        failedTaskNameSet() {
          try {
            if (!Array.isArray(this.formData.tasklist) || this.formData.tasklist.length === 0) {
              return new Set();
            }
            const seasonCountsByTaskName = {};
            this.formData.tasklist.forEach(task => {
              const name = taskDisplayName(task);
              if (!name) return;
              seasonCountsByTaskName[name] = this.getTaskSeasonCounts
                ? this.getTaskSeasonCounts(task)
                : null;
            });
            return collectFailedTaskNames(this.formData.tasklist, {
              banByTaskName: this.overviewShareBanByTaskName || {},
              errorByTaskName: this.overviewErrorByTaskName || {},
              seasonCountsByTaskName,
              getCalendarTask: name => (this.getCalendarTaskByName ? this.getCalendarTaskByName(name) : null)
            }).names;
          } catch (e) {
            return new Set();
          }
        },
        // 失败任务数量（与筛选结果同源，保证角标数字与列表一致）
        failedTaskCount() {
          try {
            return this.failedTaskNameSet.size;
          } catch (e) {
            return 0;
          }
        },
        // 失败任务筛选是否生效（用于胶囊/空态/预警条文案判断）
        isFailedFilterActive() {
          return this.taskStatusFilter === 'failed';
        },

        // 任务列表：当前可见任务数量
        tasklistVisibleCount() {
          try {
            return this.tasklistVisibleTasks.length;
          } catch (e) {
            return 0;
          }
        },

        // 总览页：任务汇总统计（服务端 /overview_task_stats 计算，浏览器只展示）
        overviewStats() {
          return this.overviewTaskStats || emptyOverviewTaskStats();
        },

        // 系统配置：插件设置当前选中的插件（无选中或已不存在时回退到第一个）
        activePluginConfigTab() {
          try {
            const names = Object.keys(this.getAvailablePlugins(this.formData.plugins) || {});
            if (names.length === 0) return '';
            if (names.includes(this.pluginConfigTab)) return this.pluginConfigTab;
            return names[0];
          } catch (e) { return ''; }
        },
        // 系统配置：当前选中插件的配置对象
        activePluginConfig() {
          try {
            const plugins = this.getAvailablePlugins(this.formData.plugins) || {};
            return plugins[this.activePluginConfigTab] || {};
          } catch (e) { return {}; }
        },
        // 是否至少配置了一个媒体服务器（决定影视发现页入库角标是否显示）
        hasConfiguredMediaServer() {
          const configured = this.mediaStatusConfigured || {};
          return !!(configured.emby || configured.feiniu);
        },
        // 系统配置：搜索来源当前选中的来源（回退到 cloudsaver）
        activeSourceConfigTab() {
          return this.sourceConfigTab === 'pansou' ? 'pansou' : 'cloudsaver';
        },
        tasklistOverallProgress() {
          try {
            const tasks = this.tasklistVisibleTasks || [];
            if (!Array.isArray(tasks) || tasks.length === 0) return null;

            let withProgressCount = 0;
            let completedCount = 0;

            tasks.forEach(task => {
              if (!task) return;
              const name = task.taskname || task.task_name;
              if (!name) return;

              const p = this.getTaskProgress ? this.getTaskProgress(name) : null;
              if (p === null || p === undefined) return;

              withProgressCount += 1;
              if (Number(p) >= 100) {
                completedCount += 1;
              }
            });

            // 若所有任务都不存在任务进度，则不显示整体进度
            if (withProgressCount === 0) return null;

            // 与单个任务进度保持一致，使用向下取整
            const pct = Math.floor((completedCount / withProgressCount) * 100);
            return Math.max(0, Math.min(100, pct));
          } catch (e) {
            return null;
          }
        },

        // 追剧日历：选中日期当天的节目数（去重后的节目名称数量）
        calendarSelectedDateShowCount() {
          try {
            if (this.calendar.manageMode) return 0;
            if (!this.calendar.selectedDate) return 0;
            const episodes = this.getEpisodesByDate(this.calendar.selectedDate);
            if (!episodes || episodes.length === 0) return 0;
            const showNames = new Set();
            episodes.forEach(episode => {
              if (episode && episode.show_name) {
                showNames.add(episode.show_name);
              }
            });
            return showNames.size;
          } catch (e) {
            return 0;
          }
        },

        // 追剧日历：选中日期当天的集数（始终按实际分集数计算，不考虑合并集）
        calendarSelectedDateEpisodeCount() {
          try {
            if (this.calendar.manageMode) return 0;
            if (!this.calendar.selectedDate) return 0;
            const episodes = this.getEpisodesByDate(this.calendar.selectedDate);
            if (!episodes || episodes.length === 0) return 0;
            
            // 始终按实际分集数计算，合并集需要展开计算
            let totalCount = 0;
            episodes.forEach(episode => {
              if (episode && episode.is_merged && episode.original_episodes && episode.original_episodes.length > 0) {
                // 合并集：使用原始集数
                totalCount += episode.original_episodes.length;
              } else {
                // 单集：计为1
                totalCount += 1;
              }
            });
            return totalCount;
          } catch (e) {
            return 0;
          }
        },

        // 追剧日历：内容管理模式下的已匹配节目数
        calendarMatchedShowCount() {
          try {
            if (!this.calendar.manageMode) return 0;
            const tasks = this.managementTasksFiltered || [];
            return tasks.filter(task => {
              return task && (task.match_tmdb_id || (task.matched_show_name && task.matched_show_name.trim() !== ''));
            }).length;
          } catch (e) {
            return 0;
          }
        },

        // 追剧日历：内容管理模式下的未匹配任务数
        calendarUnmatchedTaskCount() {
          try {
            if (!this.calendar.manageMode) return 0;
            const tasks = this.managementTasksFiltered || [];
            return tasks.filter(task => {
              return !task || (!task.match_tmdb_id && (!task.matched_show_name || task.matched_show_name.trim() === ''));
            }).length;
          } catch (e) {
            return 0;
          }
        },

        // 追剧日历：计数模块显示的值
        calendarCountValue() {
          try {
            if (this.calendar.manageMode) {
              // 内容管理模式：显示匹配和未匹配的总数
              const matched = this.calendarMatchedShowCount;
              const unmatched = this.calendarUnmatchedTaskCount;
              return matched + unmatched;
            } else {
              // 海报视图和日历视图：显示选中日期当天的集数
              return this.calendarSelectedDateEpisodeCount;
            }
          } catch (e) {
            return 0;
          }
        },

        // 追剧日历：计数模块的悬停信息
        calendarCountTooltip() {
          try {
            if (this.calendar.manageMode) {
              // 内容管理模式
              const matched = this.calendarMatchedShowCount;
              const unmatched = this.calendarUnmatchedTaskCount;
              
              // 全部匹配的情况
              if (matched > 0 && unmatched === 0) {
                return `共${matched}个节目`;
              }
              
              // 全部未匹配的情况
              if (matched === 0 && unmatched > 0) {
                return `共${unmatched}个未匹配任务`;
              }
              
              // 部分匹配的情况
              if (matched > 0 && unmatched > 0) {
                return `共${matched}个节目，${unmatched}个未匹配任务`;
              }
              
              // 匹配和未匹配的数量全都是0的情况（参考总集数为0的处理）
              return '暂无数据';
            } else {
              // 海报视图和日历视图
              const showCount = this.calendarSelectedDateShowCount;
              const episodeCount = this.calendarSelectedDateEpisodeCount;
              
              if (showCount > 0 && episodeCount > 0) {
                return `当日播出${showCount}个节目，共${episodeCount}集`;
              }
              
              // 如果节目数和集数都为0，参考总集数为0的处理
              return '暂无数据';
            }
          } catch (e) {
            return '暂无数据';
          }
        },

        // 判断是否应该显示任务列表（避免排序闪烁）
        shouldShowTasklist() {
          const { by } = this.tasklistSort || { by: 'index' };
          
          // 任务编号、任务名称、订阅时长排序不需要额外数据，可以直接显示
          if (by === 'index' || by === 'name' || by === 'subscribe_duration') {
            return true;
          }
          
          // 任务进度排序需要 taskLatestFiles 和 calendar.tasks 数据
          if (by === 'progress') {
            return this.taskLatestFiles && Object.keys(this.taskLatestFiles).length > 0 &&
                   this.calendar.tasks && Array.isArray(this.calendar.tasks) && this.calendar.tasks.length > 0;
          }
          
          // 更新时间排序需要 taskLatestRecords 数据
          if (by === 'update_time') {
            return this.taskLatestRecords && Object.keys(this.taskLatestRecords).length > 0;
          }
          
          // 默认显示
          return true;
        },

        // 海报和日历视图下过滤掉所有内容都是未匹配的分类
        filteredContentTypes() {
          if (!this.calendar.tasks || this.calendar.tasks.length === 0) {
            return this.calendar.contentTypes;
          }
          
          // 只在海报和日历视图下进行过滤
          if (this.calendar.manageMode) {
            return this.calendar.contentTypes;
          }
          
          return this.calendar.contentTypes.filter(type => {
            // 获取该分类下的所有任务
            const typeTasks = this.calendar.tasks.filter(task => (task.content_type || 'other') === type);
            
            // 如果该分类下没有任务，隐藏该分类按钮
            if (typeTasks.length === 0) {
              return false;
            }
            
            // 检查该分类下是否有匹配的任务
            const hasMatchedTask = typeTasks.some(task => 
              task.matched_show_name && task.matched_show_name.trim() !== ''
            );
            
            // 如果有匹配的任务，保留该分类按钮
            return hasMatchedTask;
          });
        },

        // 管理视图：将过滤后的任务按当前海报列数进行分栏，复用相同布局
        // 基于已加载的日历剧集构建：show_name -> poster_local_path 映射
        posterByShowName() {
          const map = {};
          try {
            (this.calendar.episodes || []).forEach(ep => {
              const key = (ep && ep.show_name) ? String(ep.show_name).trim() : '';
              const poster = ep && ep.poster_local_path;
              if (key && poster && !map[key]) map[key] = poster;
            });
          } catch (e) {}
          return map;
        },
        // 剧集索引：tmdbId|季号|集号 -> episode。
        // calendar.episodes 只在刷新时整体替换，因此该计算属性可按引用缓存，
        // 供播出时间排序/日历渲染 O(1) 查找，替代逐次 .find 线性扫描。
        episodeIndex() {
          const map = {};
          try {
            const eps = this.calendar && Array.isArray(this.calendar.episodes) ? this.calendar.episodes : [];
            for (let i = 0; i < eps.length; i++) {
              const ep = eps[i];
              if (!ep) continue;
              const tid = Number(ep.tmdb_id);
              const sn = Number(ep.season_number);
              const en = parseInt(ep.episode_number, 10); // 与原查找逻辑一致（取整）
              if (!Number.isNaN(tid) && !Number.isNaN(sn) && !Number.isNaN(en)) {
                map[tid + '|' + sn + '|' + en] = ep;
              }
            }
          } catch (e) {}
          return map;
        },
        // tmdbId -> 日历任务索引，供剧集反向匹配任务时 O(1) 查找
        taskIndexByTmdbId() {
          const map = {};
          try {
            const tasks = this.calendar && Array.isArray(this.calendar.tasks) ? this.calendar.tasks : [];
            for (let i = 0; i < tasks.length; i++) {
              const t = tasks[i];
              if (!t) continue;
              const cal = t.calendar_info || {};
              const match = cal.match || {};
              const tmdb = match.tmdb_id || cal.tmdb_id || t.match_tmdb_id || t.tmdb_id;
              if (tmdb != null && tmdb !== '' && !map[String(tmdb)]) {
                map[String(tmdb)] = t;
              }
            }
          } catch (e) {}
          return map;
        },
        
        
        filteredHistoryRecords() {
          if (!this.history.records || this.history.records.length === 0) {
            return [];
          }
          return this.history.records;
        },
        fileManagerAccountName() {
          const index = this.fileManager.selectedAccountIndex;
          const nickname = this.accountsDetail.find(account => account.index === index)?.nickname;
          return nickname ? `账号 ${index + 1}（${nickname}）` : `账号 ${index + 1}`;
        },
        fileManagerLibrarySelection() {
          const manager = this.fileManager;
          const { listContext, selectedAccountIndex, selectedFiles, currentFolder, paths } = manager;
          if (!listContext || !this.isCurrentFileManagerList(listContext) || selectedFiles.length !== 1 ||
              !Number.isInteger(selectedAccountIndex) || selectedAccountIndex < 0) return null;
          const selected = manager.fileList.find(file => file.fid === selectedFiles[0]);
          if (!selected?.dir || selected._editing || !selected.file_name || !selected.fid) return null;
          if (!['root', '0'].includes(String(currentFolder)) && String(paths.at(-1)?.fid) !== String(currentFolder)) return null;
          return {
            account_index: selectedAccountIndex,
            source_path: '/' + [...paths.map(item => item.name), selected.file_name].join('/'),
            source_fid: String(selected.fid)
          };
        },
        fileManagerLibraryDirectory() {
          const { listContext, selectedAccountIndex, currentFolder, paths } = this.fileManager;
          if (!listContext || !Number.isInteger(selectedAccountIndex) || selectedAccountIndex < 0 ||
              listContext.account_index !== selectedAccountIndex) return null;
          // 分页和排序不改变批量整理的目录，账号和 FID 必须来自同一次列表上下文。
          const sourceFid = currentFolder === 'root' ? '0' : String(currentFolder ?? '');
          const listedFid = listContext.folder_id === 'root' ? '0' : String(listContext.folder_id ?? '');
          if (!sourceFid || listedFid !== sourceFid) return null;
          if (sourceFid === '0') return { account_index: selectedAccountIndex, source_path: '/', source_fid: '0' };
          if (!Array.isArray(paths) || String(paths.at(-1)?.fid) !== sourceFid ||
              paths.some(item => typeof item?.name !== 'string' || !item.name || item.name.includes('/'))) return null;
          return {
            account_index: selectedAccountIndex,
            source_path: '/' + paths.map(item => item.name).join('/'),
            source_fid: sourceFid
          };
        },
        // 当前选中项是否全部为可云解压的压缩包（用于多选/全选时控制按钮显示）
        fileManagerSelectionCanBatchExtract() {
          const selected = this.fileManager.selectedFiles;
          if (!selected || selected.length === 0) {
            return false;
          }
          const items = this.getFileManagerSelectedItems();
          return items.length > 0 && items.every(item => !item.dir && this.isArchiveFile(item.file_name));
        },
        historyTasks() {
          // 如果已经通过API加载了所有任务名称，则使用它
          if (this.allTaskNames && this.allTaskNames.length > 0) {
            return this.allTaskNames;
          }
          
          // 否则，从当前页的历史记录中提取唯一的任务名称（后备方案）
          if (!this.history.records || this.history.records.length === 0) {
            return [];
          }
          
          const taskNames = new Set();
          this.history.records.forEach(record => {
            if (record.task_name) {
              taskNames.add(record.task_name);
            }
          });
          
          return this.sortTaskNamesByPinyin([...taskNames]);
        },
        taskNames() {
          // 从任务列表中提取唯一的任务名称
          if (!this.formData.tasklist || this.formData.tasklist.length === 0) {
            return [];
          }
          
          const taskNames = new Set();
          this.formData.tasklist.forEach(task => {
            if (task.taskname) {
              taskNames.add(task.taskname);
            }
          });
          
          return this.sortTaskNamesByPinyin([...taskNames]);
        },
        // 运行日志：筛选（全量执行，不做截断），结果缓存供 filteredRuntimeLogs 复用
        runtimeLogsFilteredAll() {
          try {
            // 注意：筛选始终在全量 runtimeLogs 上执行，截断只作用于最终渲染结果，
            // 否则「筛选出来是空的」会被误读成日志缺失
            const source = Array.isArray(this.runtimeLogs) ? this.runtimeLogs : [];
            let logs = source.slice();
            const keyword = (this.runtimeLogFilters.keyword || '').trim().toLowerCase();
            const taskName = (this.runtimeLogFilters.task || '').trim();
            const level = (this.runtimeLogFilters.level || '').trim().toUpperCase();
            
            // 如果指定了任务筛选，需要按任务块进行完整筛选
            if (taskName) {
              // 任务块解析结果按 runtimeLogs 引用 + 长度缓存，避免每次筛选重扫；
              // 这里传原始数组（不是 slice 出来的副本），缓存键才能稳定命中
              const taskBlocks = this.parseTaskBlocks(source);
              
              // 找出所有匹配任务名称的任务块索引
              const matchedBlockIndices = new Set();
              taskBlocks.forEach((block, index) => {
                if (block.taskName === taskName) {
                  matchedBlockIndices.add(index);
                }
              });
              
              // 每行所属任务块索引（一次线性扫描构建，替代逐行 findIndex 的 O(n²)）
              const lineBlockIndex = new Array(logs.length).fill(-1);
              taskBlocks.forEach((block, index) => {
                for (let i = block.startIndex; i <= block.endIndex; i++) {
                  lineBlockIndex[i] = index;
                }
              });

              // 筛选出所有匹配任务块的日志行
              const filteredLogs = [];
              logs.forEach((log, logIndex) => {
                const blockIndex = lineBlockIndex[logIndex];
                if (blockIndex !== -1 && matchedBlockIndices.has(blockIndex)) {
                  filteredLogs.push(log);
                }
              });
              
              logs = filteredLogs;
            }
            
            // 关键词筛选（在任务块筛选之后进行）
            if (keyword) {
              logs = logs.filter(log => this.getRuntimeLogLowerText(log).includes(keyword));
            }
            
            // 日志级别筛选
            if (level) {
              logs = logs.filter(log => (log.level || '').toUpperCase() === level);
            }
            
            return logs;
          } catch (e) {
            console.error('筛选运行日志时出错:', e);
            return this.runtimeLogs || [];
          }
        },
        // 运行日志：最终渲染列表（移动端倒序 + 渲染上限截断）
        filteredRuntimeLogs() {
          const all = this.runtimeLogsFilteredAll;
          if (!Array.isArray(all) || all.length === 0) {
            return [];
          }
          // 移动端（窄屏设备）：倒序显示，让最新日志在顶部
          const isMobile = window.innerWidth <= 768;
          const ordered = isMobile ? all.slice().reverse() : all;
          // 渲染上限：桌面端数组末尾是最新日志，移动端倒序后开头是最新日志，
          // 因此统一保留「最新的一端」，避免把刚写入的日志截掉
          const limit = parseInt(this.runtimeLogRenderLimit, 10);
          if (limit > 0 && ordered.length > limit) {
            return isMobile ? ordered.slice(0, limit) : ordered.slice(-limit);
          }
          return ordered;
        },
        // 运行日志：是否发生了渲染截断（用于列表顶部提示行）
        runtimeLogTruncated() {
          const all = this.runtimeLogsFilteredAll;
          const limit = parseInt(this.runtimeLogRenderLimit, 10);
          return Array.isArray(all) && limit > 0 && all.length > limit;
        },
        totalPages() {
          // 直接使用后端返回的total_pages
          if (this.history.pagination && this.history.pagination.total_pages) {
            return parseInt(this.history.pagination.total_pages);
          }
          
          // 后备方案
          return 1;
        },
        // 影视发现计算属性
        currentSubCategories() {
          return this.discovery.subCategories[this.discovery.selectedMainCategory] || [];
        }
      },
      watch: {
        formData: {
          handler(newVal, oldVal) {
            if (this.suppressConfigModifiedOnce) {
              // 消费一次抑制标志，不触发未保存提示
              this.suppressConfigModifiedOnce = false;
            } else {
              this.configModified = true;
            }
          },
          deep: true
        },
        // 名称筛选变化时重建月视图
        'calendar.nameFilter': function(newVal, oldVal) {
          if (this.calendar.viewMode === 'month') {
            this.initializeCalendarDates();
          }
        },
        // 任务筛选变化时重建月视图
        'calendar.taskFilter': function(newVal, oldVal) {
          if (this.calendar.viewMode === 'month') {
            this.initializeCalendarDates();
          }
        },
        'calendar.statusFilter': function(newVal, oldVal) {
          if (this.calendar.viewMode === 'month') {
            this.initializeCalendarDates();
          }
          try {
            localStorage.setItem('calendar_status_filter', newVal || '');
          } catch (e) {}
        },
        // 排序选项变化时重建视图数据
        'calendar.sortBy': function(newVal, oldVal) {
          if (this.calendar.viewMode === 'month') {
            this.initializeCalendarDates();
          }
        },
        'calendar.sortOrder': function(newVal, oldVal) {
          if (this.calendar.viewMode === 'month') {
            this.initializeCalendarDates();
          }
        },
        taskStatusFilter(newValue) {
          try {
            localStorage.setItem('tasklist_status_filter', newValue || '');
          } catch (e) {}
        },
        // 侧边栏折叠/展开变化时，触发布局重算
        sidebarCollapsed(val) {
          if (this.activeTab === 'calendar') {
            if (this.calendar.manageMode) {
              this.calendar.layoutTick = Date.now();
            } else if (this.calendar.viewMode === 'poster') {
              this.updateWeekDates();
            }
          }
          this.$nextTick(function() {
            this.refreshActiveTabAutoPageSize({ resetPage: false });
          });
        },
        // 页面宽度模式变化（窄/中/宽），触发布局重算
        pageWidthMode(val) {
          if (this.activeTab === 'calendar') {
            if (this.calendar.manageMode) {
              this.calendar.layoutTick = Date.now();
            } else if (this.calendar.viewMode === 'poster') {
              this.updateWeekDates();
            }
          }
          this.$nextTick(function() {
            this.refreshActiveTabAutoPageSize({ resetPage: false });
          });
        },

        historyNameFilter: {
          handler(newVal, oldVal) {
            // 延迟加载，避免频繁请求
            if (this._filterTimeout) {
              clearTimeout(this._filterTimeout);
            }
            this._filterTimeout = setTimeout(() => {
              this.loadHistoryRecords();
            }, 500);
          }
        },
        historyTaskSelected: {
          handler(newVal, oldVal) {
            // 选择任务筛选条件后立即加载数据
            this.loadHistoryRecords();
          }
        },
        historyStatusFilter: {
          handler(newVal) {
            try {
              localStorage.setItem('history_status_filter', newVal || '');
            } catch (e) {}
            this.loadHistoryRecords();
          }
        },
        'runtimeLogFilters.task': function(newVal, oldVal) {
          const viewport = this.$refs.runtimeLogViewport;
          if (!viewport) return;
          
          // 当应用任务筛选时（从空变为有值），保存当前的滚动位置
          if (!oldVal && newVal) {
            this.runtimeLogScrollPositionBeforeTaskFilter = {
              scrollTop: viewport.scrollTop,
              scrollHeight: viewport.scrollHeight
            };
          }
          // 当清空任务筛选时（从有值变为空），恢复之前保存的滚动位置
          else if (oldVal && !newVal && this.runtimeLogScrollPositionBeforeTaskFilter) {
            this.$nextTick(() => {
              const savedPosition = this.runtimeLogScrollPositionBeforeTaskFilter;
              if (savedPosition && viewport && savedPosition.scrollHeight > 0) {
                // 计算滚动位置的相对比例，以适应内容高度可能的变化
                const ratio = savedPosition.scrollTop / savedPosition.scrollHeight;
                const newScrollTop = viewport.scrollHeight * ratio;
                // 确保滚动位置在有效范围内
                viewport.scrollTop = Math.max(0, Math.min(newScrollTop, viewport.scrollHeight - viewport.clientHeight));
                // 清空保存的位置
                this.runtimeLogScrollPositionBeforeTaskFilter = null;
              } else if (savedPosition && viewport) {
                // 如果保存的 scrollHeight 为 0，直接使用保存的 scrollTop（如果有效）
                if (savedPosition.scrollTop >= 0) {
                  viewport.scrollTop = Math.min(savedPosition.scrollTop, viewport.scrollHeight);
                }
                this.runtimeLogScrollPositionBeforeTaskFilter = null;
              }
            });
          }
        },
        'runtimeLogFilters.level': function(newVal, oldVal) {
          const viewport = this.$refs.runtimeLogViewport;
          if (!viewport) return;
          
          // 当应用级别筛选时（从空变为有值），保存当前的滚动位置
          if (!oldVal && newVal) {
            this.runtimeLogScrollPositionBeforeLevelFilter = {
              scrollTop: viewport.scrollTop,
              scrollHeight: viewport.scrollHeight
            };
          }
          // 当清空级别筛选时（从有值变为空），恢复之前保存的滚动位置
          else if (oldVal && !newVal && this.runtimeLogScrollPositionBeforeLevelFilter) {
            this.$nextTick(() => {
              const savedPosition = this.runtimeLogScrollPositionBeforeLevelFilter;
              if (savedPosition && viewport && savedPosition.scrollHeight > 0) {
                // 计算滚动位置的相对比例，以适应内容高度可能的变化
                const ratio = savedPosition.scrollTop / savedPosition.scrollHeight;
                const newScrollTop = viewport.scrollHeight * ratio;
                // 确保滚动位置在有效范围内
                viewport.scrollTop = Math.max(0, Math.min(newScrollTop, viewport.scrollHeight - viewport.clientHeight));
                // 清空保存的位置
                this.runtimeLogScrollPositionBeforeLevelFilter = null;
              } else if (savedPosition && viewport) {
                // 如果保存的 scrollHeight 为 0，直接使用保存的 scrollTop（如果有效）
                if (savedPosition.scrollTop >= 0) {
                  viewport.scrollTop = Math.min(savedPosition.scrollTop, viewport.scrollHeight);
                }
                this.runtimeLogScrollPositionBeforeLevelFilter = null;
              }
            });
          }
        },
        'runtimeLogFilters.keyword': function(newVal, oldVal) {
          const viewport = this.$refs.runtimeLogViewport;
          if (!viewport) return;
          
          // 当应用内容筛选时（从空变为有值），保存当前的滚动位置
          if (!oldVal && newVal) {
            this.runtimeLogScrollPositionBeforeKeywordFilter = {
              scrollTop: viewport.scrollTop,
              scrollHeight: viewport.scrollHeight
            };
          }
          // 当清空内容筛选时（从有值变为空），恢复之前保存的滚动位置
          else if (oldVal && !newVal && this.runtimeLogScrollPositionBeforeKeywordFilter) {
            this.$nextTick(() => {
              const savedPosition = this.runtimeLogScrollPositionBeforeKeywordFilter;
              if (savedPosition && viewport && savedPosition.scrollHeight > 0) {
                // 计算滚动位置的相对比例，以适应内容高度可能的变化
                const ratio = savedPosition.scrollTop / savedPosition.scrollHeight;
                const newScrollTop = viewport.scrollHeight * ratio;
                // 确保滚动位置在有效范围内
                viewport.scrollTop = Math.max(0, Math.min(newScrollTop, viewport.scrollHeight - viewport.clientHeight));
                // 清空保存的位置
                this.runtimeLogScrollPositionBeforeKeywordFilter = null;
              } else if (savedPosition && viewport) {
                // 如果保存的 scrollHeight 为 0，直接使用保存的 scrollTop（如果有效）
                if (savedPosition.scrollTop >= 0) {
                  viewport.scrollTop = Math.min(savedPosition.scrollTop, viewport.scrollHeight);
                }
                this.runtimeLogScrollPositionBeforeKeywordFilter = null;
              }
            });
          }
        },
        activeTab(newValue, oldValue) {
          if (newValue === 'runlogs') {
            // 如果已经有日志，立即显示并滚动到底部，避免空白
            const hasLogs = Array.isArray(this.runtimeLogs) && this.runtimeLogs.length > 0;
            if (hasLogs && !this.runtimeLogInitialized) {
              // 先贴底、再显示：若先置 initialized=true，用户会看到「从顶部跳到最新」的闪现。
              // 贴底 Promise 必定 resolve（内部每步都有超时兜底），不会让内容卡在隐藏态。
              this.$nextTick(() => {
                // 统一走 sentinel 贴底（content-visibility 下 scrollHeight 不可信）
                this.scrollRuntimeLogToNewest().then(() => {
                  if (!this.runtimeLogInitialized) {
                    this.runtimeLogInitialized = true;
                  }
                });
              });
            }
            this.startRuntimeLogPolling();
          } else if (oldValue === 'runlogs') {
            this.stopRuntimeLogPolling();
            // 离开运行日志页面时重置初始化标志，下次进入时会重新初始化
            this.runtimeLogInitialized = false;
          }
          // 如果切换到任务列表页面，则刷新任务最新信息和元数据
          if (newValue === 'tasklist') {
            // 确保全局 SSE 已建立
            try { this.ensureGlobalSSE(); } catch (e) {}
            Promise.all([
              this.loadTaskLatestInfo().catch(err => {
                console.warn('加载任务最新信息失败:', err);
              }),
              this.loadTasklistMetadata().catch(err => {
                console.warn('加载任务列表元数据失败:', err);
              })
            ]).finally(() => {
              this.startTasklistAutoWatch();
              this.checkShareUrlStatus();
            });
          } else if (oldValue === 'tasklist') {
            // 离开任务列表页面时停止后台监听
            this.stopTasklistAutoWatch();
          }
          // 切换到追剧日历：立刻检查一次并启动后台监听；离开则停止监听
          if (newValue === 'calendar') {
            // 确保全局 SSE 已建立（如果连接断开，尝试重连）
            try {
              if (!this.appSSE || !this.appSSEInitialized) {
                // 重置标志，允许重连（服务器休眠后唤醒时特别有用）
                this.appSSEInitialized = false;
              }
              this.ensureGlobalSSE();
            } catch (e) {}
            // 立即检查一次（若已初始化过监听，直接调用tick引用）
            // 先本地读取一次，立刻应用“已转存”状态（不依赖轮询）
            try { this.loadCalendarEpisodesLocal && this.loadCalendarEpisodesLocal(); } catch (e) {}
            // 先启动监听以确保 tickRef 已就绪
            this.startCalendarAutoWatch();
            // 初始化签名（如果还没有），但不重置已有签名，避免触发不必要的刷新
            if (!this.calendarLatestFilesSignature) {
              this.calendarLatestFilesSignature = this.calcLatestFilesSignature(this.taskLatestFiles || {});
            }
            // 进入页面即刻用现有的最近文件重建一次进度映射，避免UI滞后
            try {
              this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(this.taskLatestFiles || {});
              this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
            } catch (e) {}
            // 立刻触发一次增量检查（但不应该触发刷新，因为只是切换标签页，没有文件变化）
            // 注意：tick 函数会检查签名变化，如果签名没有变化，不会触发刷新
            if (this.calendarAutoWatchTickRef) {
              this.calendarAutoWatchTickRef();
            }
            // 离开再返回时恢复管理模式记忆
            try {
              const savedManage = localStorage.getItem('calendar_manage_mode');
              if (savedManage === 'true') this.calendar.manageMode = true;
            } catch (e) {}
          } else if (oldValue === 'calendar') {
            this.stopCalendarAutoWatch();
          }
          // 如果切换到文件整理页面，则加载文件列表
          if (newValue === 'filemanager') {
            this.fetchAccountsDetail();
            this.loadFileListWithoutLoading(this.fileManager.currentFolder);
          } else if (oldValue === 'filemanager') {
            this.clearFileManagerSelection();
          }
          // 如果切换到影视发现页面，则加载榜单数据
          if (newValue === 'discovery') {
            this.loadDiscoveryData();
          }
          // 切换标签后重新计算自动分页，并同步跳转输入框宽度
          this.$nextTick(function() {
            this.refreshActiveTabAutoPageSize({ resetPage: false });
            if (newValue === 'history') {
              this.updateJumpPageInputWidth('history', this.gotoPage);
            }
            if (newValue === 'filemanager') {
              this.updateJumpPageInputWidth('fileManager', this.fileManager.gotoPage);
            }
          });
        },
        'fileManager.pattern': {
          handler(newValue, oldValue) {
            // 自动检测并切换命名模式
            this.detectFileManagerNamingMode();
          }
        },
        gotoPage(val) {
          this.updateJumpPageInputWidth('history', val);
        },
        'fileManager.gotoPage'(val) {
          this.updateJumpPageInputWidth('fileManager', val);
        },
      },
      methods: {
        toggleTheme() {
          this.isLightTheme = !this.isLightTheme;
          this.applyTheme();
        },
        applyTheme() {
          document.documentElement.classList.toggle('theme-light', this.isLightTheme);
          try {
            localStorage.setItem('quarkAutoSave_theme', this.isLightTheme ? 'light' : 'dark');
          } catch (e) {}
        },
        // 后台按需加载拼音库：不阻塞首屏，加载完成后清空拼音缓存并触发重排
        ensurePinyinPro() {
          try {
            if (typeof pinyinPro !== 'undefined' || this._pinyinLoadPromise) {
              return this._pinyinLoadPromise || Promise.resolve(typeof pinyinPro !== 'undefined' ? pinyinPro : null);
            }
            this._pinyinLoadPromise = new Promise((resolve) => {
              const s = document.createElement('script');
              s.src = './static/js/pinyin-pro.min.js?v=1';
              s.async = true;
              s.onload = () => {
                _pinyinCache.clear();
                this.pinyinReady = true;
                resolve(typeof pinyinPro !== 'undefined' ? pinyinPro : null);
              };
              s.onerror = () => resolve(null);
              document.head.appendChild(s);
            });
            return this._pinyinLoadPromise;
          } catch (e) {
            return Promise.resolve(null);
          }
        },
        // ---- 排序辅助函数（calendar + tasklist 共用） ----
        // 是否为移动端/触屏设备（窄屏且无 hover 能力）
        isMobileDevice() {
          if (typeof window === 'undefined' || window.innerWidth > 768) {
            return false;
          }
          try {
            return window.matchMedia('(hover: none)').matches;
          } catch (e) {
            return typeof window.ontouchstart !== 'undefined';
          }
        },
        // 是否为「选择保存到的文件夹」模态框
        isSavepathSelectModal() {
          if (!this.fileSelect.selectDir || this.fileSelect.previewRegex || this.fileSelect.selectShare || this.fileSelect.moveMode) {
            return false;
          }
          if (this.fileManager.extract.selectExtractFolderMode) {
            return false;
          }
          return this.fileSelect.modalType === 'target';
        },
        // Vue 3 模板读不到 window.document / $，类型必须放在实例上
        setFileSelectModalType(type) {
          this.fileSelect.modalType = type || '';
          const modal = document.getElementById('fileSelectModal');
          if (!modal) return;
          if (type) {
            modal.setAttribute('data-modal-type', type);
          } else {
            modal.removeAttribute('data-modal-type');
          }
        },
        hideFileSelectModal() {
          $('#fileSelectModal').modal('hide');
        },
        hideExtractFileModal() {
          $('#extractFileModal').modal('hide');
        },
        // 从日期字符串（YYYY-MM-DD）中提取月份
        getDateMonthFromString(dateStr) {
          try {
            if (!dateStr) return '';
            const parts = dateStr.split('-');
            if (parts.length >= 2) {
              return parseInt(parts[1], 10);
            }
            return '';
          } catch (e) {
            return '';
          }
        },
        // 追剧日历：获取指定日期的计数信息（用于悬停提示）
        getDateCountInfo(date) {
          try {
            if (!date) return '暂无数据';
            if (this.calendar.manageMode) return '暂无数据';
            
            const episodes = this.getEpisodesByDate(date);
            if (!episodes || episodes.length === 0) return '暂无数据';
            
            // 计算节目数（去重）
            const showNames = new Set();
            episodes.forEach(episode => {
              if (episode && episode.show_name) {
                showNames.add(episode.show_name);
              }
            });
            const showCount = showNames.size;
            
            // 计算集数（始终按实际分集数计算，不考虑合并集）
            let episodeCount = 0;
            episodes.forEach(episode => {
              if (episode && episode.is_merged && episode.original_episodes && episode.original_episodes.length > 0) {
                // 合并集：使用原始集数
                episodeCount += episode.original_episodes.length;
              } else {
                // 单集：计为1
                episodeCount += 1;
              }
            });
            
            if (showCount > 0 && episodeCount > 0) {
              return `当日播出${showCount}个节目，共${episodeCount}集`;
            }
            
            return '暂无数据';
          } catch (e) {
            return '暂无数据';
          }
        },
        // 计算来源徽标 class：多来源时使用 multi-source，单来源使用小写来源名
        // 启动任务列表轮询兜底（仅在未运行时启动）
        startTasklistPollingFallback() {
          try {
            if (!this.tasklistAutoWatchTimer) {
              this.tasklistAutoWatchTimer = setInterval(async () => {
                try {
                  const res = await axios.get('/task_latest_info');
                  if (res.data && res.data.success) {
                    const latestFiles = res.data.data.latest_files || {};
                    const sig = this.calcLatestFilesSignature(latestFiles);
                    if (sig && sig !== this.tasklistLatestFilesSignature) {
                      // 更新签名，触发热更新
                      this.tasklistLatestFilesSignature = sig;
                      this.taskLatestFiles = latestFiles;
                      void this.refreshTransferDestinations();
                      // 重新加载任务元数据，确保海报和元数据能热更新
                      await this.loadTasklistMetadata();
                    }
                  }
                } catch (e) {
                  console.warn('任务列表后台监听检查失败:', e);
                }
              }, 60000);
            }
          } catch (e) {}
        },
        // 确保全局 SSE 单例存在（仅建立一次）
        ensureGlobalSSE() {
          try {
            if (this.appSSEInitialized && this.appSSE) return;
            if (!this.appSSE) {
              this.appSSE = new EventSource('/api/calendar/stream');
            }
            this.appSSEInitialized = true;
            // 统一 onopen：SSE 成功后停止两侧轮询
            this.appSSE.onopen = () => {
              try {
                if (this.calendarAutoWatchTimer) {
                  clearInterval(this.calendarAutoWatchTimer);
                  this.calendarAutoWatchTimer = null;
                }
              } catch (e) {}
              try {
                if (this.tasklistAutoWatchTimer) {
                  clearInterval(this.tasklistAutoWatchTimer);
                  this.tasklistAutoWatchTimer = null;
                }
              } catch (e) {}
            };
            // 统一 onerror：回退到轮询，但不关闭连接，让 EventSource 自动重连
            // 注意：不在 onerror 中调用 close()，这样 EventSource 会自动尝试重连
            this.appSSE.onerror = () => {
              // 回退到轮询，确保即使 SSE 断开也能继续工作
              try {
                if (!this.calendarAutoWatchTimer && this.calendarAutoWatchTickRef) {
                  const baseIntervalMs = this.calendar && this.calendar.manageMode ? 5 * 1000 : 60 * 1000;
                  this.calendarAutoWatchTimer = setInterval(this.calendarAutoWatchTickRef, baseIntervalMs);
                  this.calendarAutoWatchTickRef();
                }
              } catch (e) {}
              try {
                if (!this.tasklistAutoWatchTimer) {
                  this.startTasklistPollingFallback();
                }
              } catch (e) {}
              // 不调用 close()，让 EventSource 自动重连
              // 如果连接长时间无法恢复，EventSource 会继续尝试重连
              // 重连成功后，onopen 会被触发，轮询会被停止
            };
            // 全局监听：任务失败登记变化 / 一轮任务跑完时刷新「待处理」统计。
            // 总览页不一定在用任务列表或日历的监听，这里单独挂一个轻量刷新，
            // 失败的瞬间页面上的数字就能更新，不用手动切标签页。
            if (!this.overviewStatsSSEListenerAdded) {
              this.overviewStatsSSEListenerAdded = true;
              try {
                this.appSSE.addEventListener('calendar_changed', (ev) => {
                  let reason = '';
                  try { reason = JSON.parse((ev && ev.data) || '{}').reason || ''; } catch (e) {}
                  if (['crontab_task_completed', 'manual_task_completed', 'reset_folder'].includes(reason)) {
                    void this.refreshTransferDestinations();
                  }
                  if (reason === 'task_error'
                      || reason === 'crontab_task_completed'
                      || reason === 'manual_task_completed'
                      || reason === 'task_updated') {
                    this.refreshOverviewTaskStatsDebounced();
                  }
                });
              } catch (e) {}
            }
            // ping 心跳占位
            try { this.appSSE.addEventListener('ping', () => {}); } catch (e) {}
          } catch (e) {
            // 忽略失败，后续可回退轮询
          }
        },
        // 任务列表海报标题（悬停：#编号 任务名称 · 状态）
        getTasklistPosterTitle(task, index) {
          try {
            const num = String(((task && task.__originalIndex !== undefined) ? task.__originalIndex : index) + 1).padStart(2, '0');
            const name = task && task.taskname ? String(task.taskname).trim() : '';
            const status = this.getTaskShowStatus(this.getCalendarTaskForTask(task) || task);
            return `#${num} ${name}${status ? ' · ' + status : ''}`;
          } catch (e) { return ''; }
        },
        // 切换任务列表视图模式并持久化
        toggleTasklistViewMode() {
          try {
            this.tasklist.viewMode = this.tasklist.viewMode === 'list' ? 'poster' : 'list';
            try { localStorage.setItem('tasklist_view_mode', this.tasklist.viewMode); } catch (e) {}
          } catch (e) {}
        },
        // 任务卡片展开/收起状态（配合 Bootstrap collapse，仅用于样式类）
        toggleTaskExpand(index) {
          this.taskExpandState[index] = !this.taskExpandState[index];
        },
        // 系统配置：全部展开/收起
        toggleAllConfigSections() {
          const ids = ['cfg_account','cfg_cookie','cfg_crontab','cfg_notify','cfg_plugins','cfg_sources','cfg_magic','cfg_episode','cfg_tasksettings','cfg_display','cfg_perf','cfg_api'];
          const allExpanded = ids.every(id => {
            const el = $(`#${id}`);
            return el.length === 0 || el.hasClass('show');
          });
          ids.forEach(id => {
            const el = $(`#${id}`);
            if (el.length) {
              if (allExpanded) { el.collapse('hide'); } else { el.collapse('show'); }
            }
          });
          this.allConfigExpanded = !allExpanded;
        },
        // 同步系统配置全部展开状态（点击单个配置卡片后更新按钮文案）
        syncConfigExpandAll() {
          setTimeout(() => {
            const ids = ['cfg_account','cfg_cookie','cfg_crontab','cfg_notify','cfg_plugins','cfg_sources','cfg_magic','cfg_episode','cfg_tasksettings','cfg_display','cfg_perf','cfg_api'];
            this.allConfigExpanded = ids.every(id => {
              const el = $(`#${id}`);
              return el.length === 0 || el.hasClass('show');
            });
          }, 0);
        },
        // 根据任务名获取对应的日历任务对象（若已加载）
        getCalendarTaskByName(taskName) {
          try {
            const key = (taskName || '').trim();
            if (!key || !this.calendar || !this.calendar.taskMapByName) return null;
            return this.calendar.taskMapByName[key] || null;
          } catch (e) { return null; }
        },
        getTaskIndex(task) {
          try {
            if (!task || typeof task !== 'object') return null;
            const raw = (task.task_index !== undefined && task.task_index !== null && task.task_index !== '')
              ? task.task_index
              : task.__originalIndex;
            if (raw === undefined || raw === null || raw === '') return null;
            const idx = Number(raw);
            if (!Number.isInteger(idx) || idx < 0) return null;
            return idx;
          } catch (e) { return null; }
        },
        getTaskSavePath(task) {
          try {
            if (!task || typeof task !== 'object') return '';
            let value = task.savepath || task.save_path || '';
            if (!value) {
              const calendarTask = this.getCalendarTaskForTask(task);
              value = calendarTask && (calendarTask.save_path || calendarTask.savepath) || '';
            }
            value = String(value || '').trim().replace(/\\/g, '/').replace(/\/+/g, '/');
            if (!value) return '';
            if (!value.startsWith('/')) value = '/' + value;
            if (value.length > 1) value = value.replace(/\/+$/, '');
            return value;
          } catch (e) { return ''; }
        },
        getTaskLatestFile(task) {
          try {
            if (!task) return '';
            const path = this.getTaskSavePath(task);
            const identity = taskIdentity(task, path);
            if (identity && Object.hasOwn(this.taskLatestFiles || {}, identity)) return this.taskLatestFiles[identity];
            if (path && this.taskLatestFiles && this.taskLatestFiles[path]) return this.taskLatestFiles[path];
            const calendarTask = typeof task === 'object' ? this.getCalendarTaskForTask(task) : null;
            if (calendarTask && calendarTask.latest_file) return calendarTask.latest_file;
            const name = typeof task === 'string' ? task : (task.taskname || task.task_name || '');
            return (this.taskLatestFiles && this.taskLatestFiles[name]) || '';
          } catch (e) { return ''; }
        },
        getTaskLatestRecord(task) {
          try {
            if (!task) return null;
            const path = this.getTaskSavePath(task);
            const identity = taskIdentity(task, path);
            if (identity && Object.hasOwn(this.taskLatestRecords || {}, identity)) return this.taskLatestRecords[identity];
            if (path && this.taskLatestRecords && this.taskLatestRecords[path]) return this.taskLatestRecords[path];
            const calendarTask = typeof task === 'object' ? this.getCalendarTaskForTask(task) : null;
            if (calendarTask && calendarTask.latest_record) return calendarTask.latest_record;
            const name = typeof task === 'string' ? task : (task.taskname || task.task_name || '');
            return (this.taskLatestRecords && this.taskLatestRecords[name]) || null;
          } catch (e) { return null; }
        },
        getCalendarTaskForTask(taskOrName) {
          try {
            if (taskOrName == null || taskOrName === '') return null;
            if (typeof taskOrName === 'object') {
              const idx = this.getTaskIndex(taskOrName);
              if (idx != null && this.calendar && this.calendar.taskMapByIndex && this.calendar.taskMapByIndex[idx] != null) {
                return this.calendar.taskMapByIndex[idx];
              }
              return this.getCalendarTaskByName(taskOrName.taskname || taskOrName.task_name);
            }
            return this.getCalendarTaskByName(taskOrName);
          } catch (e) { return null; }
        },
        // 统一更新日历任务列表并同步重建 O(1) 任务名/索引映射。
        // 整体替换映射对象只触发一次响应式通知，优于逐个 $set 触发大量更新。
        setCalendarTasks(tasks) {
          try {
            this.calendar.tasks = Array.isArray(tasks) ? tasks : [];
            const map = {};
            const mapByIndex = {};
            for (let i = 0; i < this.calendar.tasks.length; i++) {
              const t = this.calendar.tasks[i];
              const key = (t && (t.task_name || t.taskname || '')).trim();
              if (key) map[key] = t;
              const idx = this.getTaskIndex(t);
              if (idx != null) mapByIndex[idx] = t;
            }
            this.calendar.taskMapByName = map;
            this.calendar.taskMapByIndex = mapByIndex;
            return this.calendar.tasks;
          } catch (e) {
            this.calendar.tasks = [];
            this.calendar.taskMapByName = {};
            this.calendar.taskMapByIndex = {};
            return this.calendar.tasks;
          }
        },
        // 将任务列表项适配为获取海报所需的 episode-like 对象
        getTasklistPosterLikeEpisode(task) {
          try {
            const calTask = this.getCalendarTaskForTask(task);
            // 复用管理视图的取海报逻辑（优先匹配海报）
            if (calTask) return this.getTaskPosterLikeEpisode(calTask);
            // 兜底：仅返回空对象，getEpisodePosterUrl 内部会处理默认图
            return { poster_local_path: '' };
          } catch (e) { return { poster_local_path: '' }; }
        },
        // 任务列表排序：获取显示名称
        // 任务列表排序：保存到localStorage
        saveTasklistSort() {
          try {
            localStorage.setItem('tasklist_sort_options', JSON.stringify({ by: this.tasklistSort.by, order: this.tasklistSort.order }));
          } catch (e) {}
        },
        // 任务列表排序：切换排序字段
        // 仅切换排序字段，不改变当前升降序
        changeTasklistSortBy(by) {
          if (!['index','name','progress','update_time','airtime','subscribe_duration'].includes(by)) return;
          if (this.tasklistSort.by !== by) {
            this.tasklistSort.by = by;
            // 不重置、不切换 order，保持现状
            this.saveTasklistSort();
            // 不再调用 applyTasklistSort，因为现在使用计算属性
          }
        },
        // 任务列表排序：切换升降序
        toggleTasklistSortOrder() {
          this.tasklistSort.order = this.tasklistSort.order === 'asc' ? 'desc' : 'asc';
          this.saveTasklistSort();
          // 不再调用 applyTasklistSort，因为现在使用计算属性
        },
        // 追剧日历排序：保存到localStorage
        saveCalendarSort() {
          try {
            localStorage.setItem('calendar_sort_options', JSON.stringify({ by: this.calendar.sortBy, order: this.calendar.sortOrder }));
          } catch (e) {}
        },
        // 追剧日历排序：切换排序字段
        changeCalendarSortBy(by) {
          if (!['name','airtime'].includes(by)) return;
          if (this.calendar.sortBy !== by) {
            this.calendar.sortBy = by;
            this.saveCalendarSort();
            // 重新构建视图数据以应用新的排序
            if (this.calendar.viewMode === 'month') {
              this.initializeCalendarDates();
            }
          }
        },
        // 追剧日历排序：切换升降序
        toggleCalendarSortOrder() {
          this.calendar.sortOrder = this.calendar.sortOrder === 'asc' ? 'desc' : 'asc';
          this.saveCalendarSort();
          // 重新构建视图数据以应用新的排序
          if (this.calendar.viewMode === 'month') {
            this.initializeCalendarDates();
          }
        },
        // 获取排序后的任务列表（不修改原始数据，避免触发 configModified）
        getSortedTasklist() {
          try {
            void this.pinyinReady; // 依赖拼音库加载状态，就绪后自动重排
            const { by, order } = this.tasklistSort || { by: 'index', order: 'asc' };
            const factor = order === 'desc' ? -1 : 1;
            // Schwartzian 变换：先一次性预计算排序键，避免比较器内反复转拼音/查进度。
            const parseDateKey = (raw) => {
              if (!raw) return null;
              const s = String(raw).trim();
              let m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
              if (m) return parseInt(`${m[1]}${m[2]}${m[3]}`, 10);
              m = s.match(/(\d{1,2})[-/](\d{1,2})/);
              if (m) {
                const mm = m[1].padStart(2, '0');
                const dd = m[2].padStart(2, '0');
                return parseInt(`9999${mm}${dd}`, 10);
              }
              return null;
            };
            const parseTimeMinutes = (raw) => {
              if (!raw) return null;
              const s = String(raw).trim();
              const m = s.match(/([0-2]?\d):([0-5]\d)/);
              if (!m) return null;
              const h = parseInt(m[1], 10);
              const min = parseInt(m[2], 10);
              if (Number.isNaN(h) || Number.isNaN(min)) return null;
              const hh = Math.max(0, Math.min(23, h));
              const mm = Math.max(0, Math.min(59, min));
              return hh * 60 + mm;
            };
            const getSinceMs = (task) => {
              const normalized = this.normalizeShareSubscribedSince(task && task.shareurl_subscribed_since);
              if (!normalized) return null;
              const parts = String(normalized).trim().split(/\s+/);
              const dp = parts[0].split('-').map(Number);
              if (dp.length !== 3 || dp.some((n) => Number.isNaN(n))) return null;
              let h = 0, min = 0, sec = 0;
              if (parts[1]) {
                const tp = parts[1].split(':').map(Number);
                if (tp.length >= 3 && tp.every((n) => !Number.isNaN(n))) {
                  h = tp[0]; min = tp[1]; sec = tp[2];
                }
              }
              return new Date(dp[0], dp[1] - 1, dp[2], h, min, sec).getTime();
            };
            const withIndex = (this.formData.tasklist || []).map((t, idx) => {
              const name = ((t && (t.taskname || t.task_name)) || '').toString();
              const item = { t, idx, name, nameKey: toPinyin(name) };
              if (by === 'airtime') {
                const raw = this.getTaskNextAirRaw(name);
                item.airHasDate = !!(raw && raw.date && String(raw.date).trim() !== '');
                item.airDateKey = item.airHasDate ? (parseDateKey(raw.date) ?? 0) : 0;
                item.airMinutes = parseTimeMinutes(raw && raw.time);
              } else if (by === 'progress') {
                const p = this.getTaskProgress(t);
                item.progress = (p != null) ? Number(p) : -1;
                const calTask = this.getCalendarTaskForTask(t) || t;
                const status = this.getTaskShowStatus(calTask) || '';
                item.statusPriority = status === '本季终' ? 1 : status === '已取消' ? 2 : status === '已完结' ? 3 : 0;
                const total = this.getTaskTotalCount(calTask || {});
                const aired = this.getTaskAiredCount(calTask || {});
                item.broadcastPct = (total > 0) ? aired / total : 0;
                item.total = total;
                item.number = parseInt(name.match(/^#?(\d+)/)?.[1] || '0');
              } else if (by === 'update_time') {
                const rec = this.getTaskLatestRecord(t);
                item.updateTime = (rec && rec.full) ? new Date(rec.full).getTime() : 0;
              } else if (by === 'subscribe_duration') {
                item.sinceMs = getSinceMs(t);
              } else {
                item.number = parseInt(name.match(/^#?(\d+)/)?.[1] || '0');
              }
              return item;
            });
            withIndex.sort((a, b) => {
              let cmp = 0;
              if (by === 'name') {
                if (a.nameKey < b.nameKey) cmp = -1; else if (a.nameKey > b.nameKey) cmp = 1;
              } else if (by === 'airtime') {
                // 1) 有播出日期的在前；2) 日期；3) 时间（缺失排当日末尾）；4) 名称拼音
                if (a.airHasDate !== b.airHasDate) {
                  cmp = a.airHasDate ? -1 : 1;
                } else if (a.airHasDate && a.airDateKey !== b.airDateKey) {
                  cmp = a.airDateKey - b.airDateKey;
                } else {
                  const aHasTime = a.airMinutes != null;
                  const bHasTime = b.airMinutes != null;
                  if (aHasTime || bHasTime) {
                    const sentinel = 24 * 60 + 1;
                    const diff = (aHasTime ? a.airMinutes : sentinel) - (bHasTime ? b.airMinutes : sentinel);
                    if (diff !== 0) {
                      cmp = diff;
                    } else if (a.nameKey < b.nameKey) {
                      cmp = -1;
                    } else if (a.nameKey > b.nameKey) {
                      cmp = 1;
                    }
                  } else if (a.nameKey < b.nameKey) {
                    cmp = -1;
                  } else if (a.nameKey > b.nameKey) {
                    cmp = 1;
                  }
                }
              } else if (by === 'progress') {
                cmp = a.progress - b.progress;
                if (cmp === 0) {
                  cmp = a.statusPriority - b.statusPriority;
                  if (cmp === 0) {
                    cmp = a.broadcastPct - b.broadcastPct;
                    if (cmp === 0) {
                      cmp = a.total - b.total;
                      if (cmp === 0) cmp = a.number - b.number;
                    }
                  }
                }
              } else if (by === 'update_time') {
                cmp = a.updateTime - b.updateTime;
              } else if (by === 'subscribe_duration') {
                const aMissing = a.sinceMs == null;
                const bMissing = b.sinceMs == null;
                if (aMissing !== bMissing) {
                  cmp = aMissing ? 1 : -1;
                } else if (!aMissing && a.sinceMs !== b.sinceMs) {
                  cmp = b.sinceMs - a.sinceMs;
                } else if (a.idx !== b.idx) {
                  cmp = b.idx - a.idx;
                }
              } else {
                cmp = a.number - b.number;
              }
              if (cmp === 0) cmp = a.idx - b.idx; // 稳定
              return cmp * factor;
            });
            // 返回带原始索引的任务对象，确保直接引用原始数据
            return withIndex.map(x => {
              const task = x.t;
              task.__originalIndex = x.idx;
              return task;
            });
          } catch (e) {
            return (this.formData.tasklist || []).map((t, idx) => {
              t.__originalIndex = idx;
              return t;
            });
          }
        },
        // 选择日历日期
        selectCalendarDate(day) {
          try {
            if (!day || !day.date) return;

            // 解析点击的日期
            const dateParts = day.date.split('-');
            if (dateParts.length !== 3) return;

            const clickedYear = parseInt(dateParts[0], 10);
            const clickedMonth = parseInt(dateParts[1], 10) - 1; // 月份从0开始
            const clickedDay = parseInt(dateParts[2], 10);

            // 获取当前视图的年份和月份
            const currentYear = this.calendar.currentDate.getFullYear();
            const currentMonth = this.calendar.currentDate.getMonth();

            // 如果点击的日期不在当前月份，切换到对应月份
            if (clickedYear !== currentYear || clickedMonth !== currentMonth) {
              this.calendar.currentDate = new Date(clickedYear, clickedMonth, clickedDay);
              this.calendar.selectedDate = day.date;
              this.initializeCalendarDates();
            } else {
              // 如果点击的日期已经是选中日期，则取消选择，恢复为今天
              if (this.calendar.selectedDate === day.date) {
                const today = new Date();
                this.calendar.selectedDate = this.formatDateToYYYYMMDD(today);
              } else {
                // 否则选中点击的日期
                this.calendar.selectedDate = day.date;
              }
            }
          } catch (e) {}
        },
        // 选择海报视图日期
        selectPosterDate(dateStr) {
          try {
            if (!dateStr) return;
            this.calendar.selectedDate = dateStr;
          } catch (e) {}
        },
        // 根据日期字符串获取当日剧集数组
        getEpisodesByDate(dateStr) {
          if (!dateStr) return [];
          // 在 monthWeeks 结构里查找对应日期的 episodes
          for (const week of (this.calendar.monthWeeks || [])) {
            for (const d of (week.days || [])) {
              if (d.date === dateStr) {
                return Array.isArray(d.episodes) ? d.episodes : [];
              }
            }
          }
          return [];
        },
        // --- 显示设置拖拽排序 ---
        onDisplayDragStart(e, key) {
          try {
            e.dataTransfer.setData('text/plain', key);
            // 为原位置元素添加半透明视觉，表示“已被拖起”
            const origin = e.target.closest('.draggable-item');
            if (origin) origin.classList.add('drag-origin');
          } catch (err) {}
        },
        onDisplayDrop(e, targetKey) {
          try {
            const sourceKey = (e.dataTransfer && e.dataTransfer.getData('text/plain')) || '';
            if (!sourceKey || sourceKey === targetKey) return;
            const order = (this.formData && this.formData.button_display_order) ? this.formData.button_display_order.slice() : [];
            const from = order.indexOf(sourceKey);
            const to = order.indexOf(targetKey);
            if (from === -1 || to === -1) return;
            order.splice(from, 1);
            order.splice(to, 0, sourceKey);
            this.formData.button_display_order = order;
          } catch (err) {}
        },
        onDisplayDragOver(e) {
          try {
            // 使用“move”效果，避免浏览器默认的“copy/+”指示
            e.dataTransfer.dropEffect = 'move';
          } catch (err) {}
        },
        onDisplayDragEnd(e) {
          try {
            // 拖拽结束时移除所有占位/高亮样式
            const items = document.querySelectorAll('#display-setting-draggable .draggable-item');
            items.forEach(el => el.classList.remove('drag-origin', 'drag-over'));
          } catch (err) {}
        },
        getAutoExtractArchiveLabel(mode) {
          switch (mode) {
            case 'keep_structure_keep_archive':
              return '保持原目录结构，保留压缩包';
            case 'flat_files_keep_archive':
              return '扁平化提取文件，保留压缩包';
            case 'keep_structure_delete_archive':
              return '保持原目录结构，删除压缩包';
            case 'flat_files_delete_archive':
              return '扁平化提取文件，删除压缩包';
            case 'disabled':
              return '禁用';
            default:
              return '未设置';
          }
        },
        getInheritAutoExtractArchiveLabel() {
          const settings = this.formData && this.formData.task_settings ? this.formData.task_settings : {};
          const mode = settings.auto_extract_archive || 'disabled';
          const text = this.getAutoExtractArchiveLabel(mode);
          return `继承全局设置：${text}`;
        },
        getDisplayLabel(key) {
          const map = {
            refresh_plex: '刷新 Plex 媒体库',
            refresh_alist: '刷新 AList 目录',
            run_task: '运行此任务',
            delete_task: '删除此任务',
            latest_transfer_file: '最近转存文件',
            season_counts: '集数信息统计',
            latest_update_date: '最近更新日期',
            task_progress: '当前任务进度',
            show_status: '电视节目状态',
            today_update_indicator: '当日更新标识'
          };
          return map[key] || key;
        },
        // 显示设置悬停说明
        getDisplayHelp(key) {
          const help = {
            // 按钮类
            refresh_plex: '手动刷新Plex媒体库按钮，仅在正确配置Plex插件时显示并生效',
            refresh_alist: '手动刷新AList目录按钮，仅在正确配置AList插件时显示并生效',
            run_task: '手动运行任务按钮，仅在任务资源有效时显示并生效',
            delete_task: '删除任务按钮，操作不可撤回，请谨慎使用',

            // 信息类
            latest_transfer_file: '任务最近一次成功转存的文件名（剧集编号），需该任务有过成功转存记录才会显示',
            season_counts: '已转存集数/已播出集数/节目总集数，末尾的 + 表示 TMDB 当前只返回了已知集数，任务仍会继续追踪',
            latest_update_date: '任务最近一次成功转存的日期，需该任务有过成功转存记录才会显示',
            task_progress: '已转存集数占已播出集数的百分比，标记“已知”表示当前总集数仍可能增加',
            show_status: '电视节目的完播状态（如：本季终/已完结/已取消），依赖TMDB匹配的元数据，仅在配置了TMDB API、任务成功匹配到条目且节目已完播时显示',
            today_update_indicator: '任务在当日产生转存记录后，将显示当日更新标识'
          };
          return help[key] || '设置该项目在任务列表中的显示行为：始终显示/悬停显示/禁用，个别项目受插件或TMDB匹配状态影响是否生效或展示';
        },
        // ----- 任务列表新增显示：集数统计/任务进度/节目状态 -----
        getTaskSeasonCounts(taskNameOrTask) {
          try {
            if (!taskNameOrTask) return null;
            const t = (typeof taskNameOrTask === 'object')
              ? (this.getCalendarTaskForTask(taskNameOrTask) || taskNameOrTask)
              : this.getCalendarTaskByName(taskNameOrTask);
            if (!t || !t.season_counts) return null;
            const sc = t.season_counts || {};
            const transferred = Number(sc.transferred_count || 0);
            const aired = Number(sc.aired_count || 0);
            const total = Number(sc.total_count || 0);
            if (transferred === 0 && aired === 0 && total === 0) return null;
            return {
              transferred,
              aired,
              total,
              provisional: !!sc.is_count_provisional,
              terminal: !!sc.is_terminal,
              manualStatus: sc.manual_status || '',
              statusSource: sc.status_source || ''
            };
          } catch (e) { return null; }
        },
        formatSeasonCounts(sc) {
          try {
            if (!sc) return '';
            const total = `${sc.total}${sc.provisional ? '+' : ''}`;
            // 为斜杠包裹span，便于单独微调位置
            return `${sc.transferred} <span class="count-slash">/</span> ${sc.aired} <span class="count-slash">/</span> ${total}`;
          } catch (e) { return ''; }
        },
        getTaskTotalCountDisplay(taskNameOrTask) {
          try {
            const sc = this.getTaskSeasonCounts(taskNameOrTask);
            if (!sc) return '';
            return `${sc.total}${sc.provisional ? '+' : ''}`;
          } catch (e) { return ''; }
        },
        getTaskProgress(taskNameOrTask) {
          try {
            const sc = this.getTaskSeasonCounts(taskNameOrTask);
            if (!sc) return null;
            if (sc.aired <= 0) return 0;
            const pct = Math.floor((sc.transferred / sc.aired) * 100);
            return Math.max(0, Math.min(100, pct));
          } catch (e) { return null; }
        },
        getTaskProgressDisplay(taskNameOrTask) {
          try {
            const progress = this.getTaskProgress(taskNameOrTask);
            if (progress === null || progress === undefined) return '';
            const sc = this.getTaskSeasonCounts(taskNameOrTask);
            return `${progress}%${sc && sc.provisional ? '（已知）' : ''}`;
          } catch (e) { return ''; }
        },
        isMovieTask(task) {
          try {
            if (!task) return false;
            const match = (task.calendar_info && task.calendar_info.match) || task.match || {};
            if (match.media_type === 'movie') return true;
            let contentType = task.content_type
              || (task.calendar_info && task.calendar_info.extracted && task.calendar_info.extracted.content_type)
              || '';
            if (!contentType) {
              const calTask = this.getCalendarTaskForTask(task);
              if (calTask && calTask.match && calTask.match.media_type === 'movie') return true;
              contentType = (calTask && calTask.content_type) || '';
            }
            if (contentType === 'movie') return true;
            if (!contentType || contentType === 'other') {
              const pathLower = String(task.savepath || '').toLowerCase();
              return ['电影', '影片', 'movie', 'film'].some(keyword => pathLower.includes(keyword));
            }
            return false;
          } catch (e) {
            return false;
          }
        },
        hasTaskTransferRecord(task) {
          try {
            if (!task) return false;
            if (this.getTaskLatestRecord(task) || this.getTaskLatestFile(task)) return true;
            const sc = this.getTaskSeasonCounts(task);
            return !!(sc && sc.transferred >= 1);
          } catch (e) {
            return false;
          }
        },
        isTaskTransferComplete(task) {
          try {
            if (!task) return false;
            if (this.isMovieTask(task)) {
              return this.hasTaskTransferRecord(task);
            }
            const sc = this.getTaskSeasonCounts(task);
            if (!sc) return false;
            return sc.total > 0 && sc.transferred >= sc.total;
          } catch (e) {
            return false;
          }
        },
        shouldShowShareUrlBan(task) {
          try {
            if (!task) return false;
            const name = task.taskname || task.task_name || '';
            if (!name) return false;
            // 本地方才修好链接的任务优先按「可运行」显示，等服务器重新验链覆盖
            if (this.shareBanClearedNames && this.shareBanClearedNames[name]) return false;
            const ban = this.overviewShareBanByTaskName[name];
            return !!(ban && String(ban).trim() !== '');
          } catch (e) {
            return false;
          }
        },
        // 记录某个任务刚从本地修复了分享链接（改链接必然先清掉失效标记）
        // 显式传 task 名而非依赖 task 对象：删改任务后索引会整体重排，对象引用可能已经失效
        markTaskShareBanCleared(task) {
          try {
            const name = taskDisplayName(task);
            if (!name) return;
            // 创建任务弹窗里的草稿不在任务列表内，不该影响列表上的失效提示
            const tasklist = (this.formData && Array.isArray(this.formData.tasklist))
              ? this.formData.tasklist
              : [];
            if (!tasklist.some(item => taskDisplayName(item) === name)) return;
            if (!this.shareBanClearedNames) this.shareBanClearedNames = {};
            this.shareBanClearedNames[name] = true;
            // 列表页下一次拿到新结果前，映射里的旧结论会经 applyOverviewShareBans
            // 把警告文案再写回任务，所以这里连旧结论一起解除
            if (this.overviewShareBanByTaskName) {
              delete this.overviewShareBanByTaskName[name];
            }
          } catch (e) {}
        },
        // 验链又失败了：撤销上面的本地修复，让按钮和警告重新回到失效态
        markTaskShareBanActive(task, message) {
          try {
            const name = taskDisplayName(task);
            if (!name) return;
            if (this.shareBanClearedNames) {
              delete this.shareBanClearedNames[name];
            }
            const ban = message || (task && task.shareurl_ban) || '';
            if (!ban) return;
            if (!this.overviewShareBanByTaskName) this.overviewShareBanByTaskName = {};
            this.overviewShareBanByTaskName[name] = ban;
          } catch (e) {}
        },
        getTaskShowStatus(taskNameOrTask) {
          try {
            // 如果传入的是任务对象，直接使用其状态
            if (taskNameOrTask && typeof taskNameOrTask === 'object') {
              const s = (taskNameOrTask.matched_status ? String(taskNameOrTask.matched_status) : '').trim();
              if (!s) return '';
              // 仅在这些状态展示
              if (['本季终', '已完结', '已取消'].includes(s)) return s;
              return '';
            }
            
            // 如果传入的是任务名字符串，通过任务名映射 O(1) 查找
            if (!taskNameOrTask) return '';
            const t = this.getCalendarTaskByName(taskNameOrTask);
            const s = (t && t.matched_status ? String(t.matched_status) : '').trim();
            if (!s) return '';
            // 仅在这些状态展示
            if (['本季终', '已完结', '已取消'].includes(s)) return s;
            return '';
          } catch (e) { return ''; }
        },
        // 获取任务节目状态的悬停提示
        getTaskShowStatusTooltip(task) {
          try {
            if (!task) return '';
            const taskName = task.task_name || task.taskname || '';
            const status = this.getTaskShowStatus(task);
            if (status) {
              return `${taskName} · ${status}`;
            }
            return taskName;
          } catch (e) { 
            return task.task_name || task.taskname || '';
          }
        },
        getTaskCalendarMeta(task) {
          try {
            return this.getCalendarTaskForTask(task) || task || null;
          } catch (e) { return task || null; }
        },
        getTaskManualStatus(task) {
          try {
            const meta = this.getTaskCalendarMeta(task);
            return meta && meta.manual_status ? String(meta.manual_status).trim() : '';
          } catch (e) { return ''; }
        },
        canOverrideTaskStatus(task) {
          try {
            const meta = this.getTaskCalendarMeta(task);
            const tmdbId = meta && (meta.match_tmdb_id || meta.tmdb_id || (meta.match && meta.match.tmdb_id));
            if (!meta || !tmdbId || this.isMovieTask(meta)) return false;
            const status = String(meta.matched_status || '').trim();
            const manual = this.getTaskManualStatus(meta);
            return manual === 'ended' || !['本季终', '已完结', '已取消'].includes(status);
          } catch (e) { return false; }
        },
        getTaskStatusOverrideLabel(task) {
          return this.getTaskManualStatus(task) === 'ended' ? '恢复自动判断' : '标记为已完结';
        },
        async toggleTaskStatusOverride(task) {
          try {
            const meta = this.getTaskCalendarMeta(task);
            if (!meta) return;
            const manual = this.getTaskManualStatus(meta) === 'ended';
            const action = manual ? '恢复自动判断' : '标记为已完结';
            if (!confirm(`确定要${action}「${meta.task_name || meta.taskname || ''}」吗？`)) return;
            const taskIndex = this.getTaskIndex(task);
            const response = await axios.post('/api/calendar/task_status_override', {
              task_name: meta.task_name || meta.taskname || '',
              task_index: taskIndex,
              status: manual ? null : 'ended'
            });
            if (!response.data || !response.data.success) {
              this.showToast((response.data && response.data.message) || `${action}失败`);
              return;
            }
            this.showToast(response.data.message || `${action}成功`);
            this.calendar.hasLoaded = false;
            await this.loadCalendarData();
          } catch (e) {
            this.showToast('设置任务状态失败：' + (e.response?.data?.message || e.message));
          }
        },
        // 获取节目本地播出时间的展示文本
        getTaskAirTimeDisplay(taskNameOrTask) {
          try {
            let t = taskNameOrTask;
            if (typeof taskNameOrTask === 'string') {
              const name = taskNameOrTask;
              t = this.getCalendarTaskByName(name);
              if (!t && Array.isArray(this.formData.tasklist)) {
                t = this.formData.tasklist.find(x => (x.taskname || x.task_name) === name);
              }
            } else if (taskNameOrTask && typeof taskNameOrTask === 'object') {
              t = this.getCalendarTaskForTask(taskNameOrTask) || taskNameOrTask;
            }
            if (!t) return '';
            const val = (t.local_air_time) 
              || (t.calendar_info && t.calendar_info.local_air_time)
              || '';
            const norm = String(val || '').trim();
            if (!norm) return '';
            return norm;
          } catch (e) {
            return '';
          }
        },
        // 内部工具：获取“已转存集数下一集”的原始播出日期和播出时间
        // 返回值格式：{ date: string, time: string }
        // - date：优先 air_date_local，其次 display_air_date / air_date，可能为 YYYY-MM-DD 或其他兼容格式；若无则为 ''
        // - time：任务的本地播出时间展示（如 '19:40' 或 '19:40 +1d'），可能为空字符串
        getTaskNextAirRaw(taskNameOrTask) {
          try {
            // 先获取原有的播出时间展示（例如 19:40 或 19:40 +1d），作为回退
            const airTime = this.getTaskAirTimeDisplay(taskNameOrTask);

            // 规范化任务名称
            const taskName = (typeof taskNameOrTask === 'string')
              ? taskNameOrTask
              : (taskNameOrTask && (taskNameOrTask.task_name || taskNameOrTask.taskname)) || '';
            const calendarTask = (typeof taskNameOrTask === 'object')
              ? this.getCalendarTaskForTask(taskNameOrTask)
              : this.getCalendarTaskByName(taskName);
            if (!taskName && !calendarTask) {
              return { date: '', time: airTime };
            }

            // 需要日历任务和本地剧集数据，否则回退为仅时间
            if (!calendarTask || !this.calendar || !Array.isArray(this.calendar.episodes) || this.calendar.episodes.length === 0) {
              return { date: '', time: airTime };
            }

            // 当前匹配季号：仅使用 matched_latest_season_number
            const seasonNumber = (calendarTask.matched_latest_season_number != null)
              ? Number(calendarTask.matched_latest_season_number)
              : null;
            if (!seasonNumber || Number.isNaN(seasonNumber) || seasonNumber <= 0) {
              return { date: '', time: airTime };
            }

            // 已转存集数：来自 season_counts.transferred_count
            const transferred = Number((calendarTask.season_counts && calendarTask.season_counts.transferred_count) || 0);
            const nextEpNumber = transferred > 0 ? transferred + 1 : 1;

            // 在本地剧集列表中查找对应 tmdb_id + season_number 的下一集
            const tmdbId = (calendarTask.match_tmdb_id)
              || (calendarTask.match && calendarTask.match.tmdb_id)
              || calendarTask.tmdb_id
              || null;
            if (!tmdbId) {
              return { date: '', time: airTime };
            }

            // 通过预构建索引 O(1) 查找下一集
            const nextEp = this.episodeIndex[Number(tmdbId) + '|' + Number(seasonNumber) + '|' + nextEpNumber] || null;
            if (!nextEp) {
              return { date: '', time: airTime };
            }

            // 优先使用 air_date_local；若无则回退到 display_air_date / air_date
            const rawDate = (nextEp.air_date_local || nextEp.display_air_date || nextEp.air_date || '') || '';
            if (!rawDate) {
              return { date: '', time: airTime };
            }

            return { date: rawDate, time: airTime };
          } catch (e) {
            // 任意异常都回退为原有的时间展示，保证不影响原功能
            return { date: '', time: this.getTaskAirTimeDisplay(taskNameOrTask) };
          }
        },
        // 获取“已转存集数下一集”的本地播出日期 + 时间展示文本（任务列表海报视图使用）
        getTaskNextAirDateTimeDisplay(taskNameOrTask) {
          try {
            const { date: rawDate, time: airTime } = this.getTaskNextAirRaw(taskNameOrTask);
            if (!rawDate && !airTime) return '';
            if (!rawDate) return airTime;

            // 日期格式统一为 MM-DD
            let mmdd = rawDate;
            const m = String(rawDate).match(/^\d{4}-(\d{2})-(\d{2})/);
            if (m) {
              mmdd = `${m[1]}-${m[2]}`;
            } else if (rawDate.length >= 5) {
              // 简单兜底：截取最后 5 位，兼容已有本地格式
              mmdd = rawDate.slice(-5);
            }

            // 组合“日期 + 播出时间”，若没有时间则仅显示日期
            if (airTime) {
              return `${mmdd} ${airTime}`;
            }
            return mmdd;
          } catch (e) {
            // 任意异常都回退为原有的时间展示，保证不影响原功能
            return this.getTaskAirTimeDisplay(taskNameOrTask);
          }
        },
        // 获取管理视图卡片展示用：实时“已转存集数”（优先使用进度映射，其次回退到任务自带的 season_counts）
        getTaskTransferredCount(task) {
          try {
            if (!task) return 0;
            return Number((task && task.season_counts && task.season_counts.transferred_count) || 0);
          } catch (e) { return 0; }
        },
        // 获取管理视图卡片展示用：已播出集数（直接来自任务元数据）
        getTaskAiredCount(task) {
          try { return Number((task && task.season_counts && task.season_counts.aired_count) || 0); } catch (e) { return 0; }
        },
        // 获取下一个待播集的播出日期（用于内容管理模式排序）
        // 返回值：{ date: string, time: number }，date 为 YYYY-MM-DD 格式，time 为分钟数（0-1439），如果不存在则返回 null
        getTaskNextAirDateForSort(task) {
          try {
            if (!task) return null;
            const airedCount = this.getTaskAiredCount(task);
            const nextEpNumber = airedCount + 1;
            
            // 获取任务的 tmdb_id 和 season_number
            const tmdbId = task.match_tmdb_id || task.tmdb_id;
            const seasonNumber = task.latest_season_number || task.season_number;
            
            if (!tmdbId || !seasonNumber) return null;
            
            // 通过预构建索引 O(1) 查找对应的下一集
            if (!this.calendar || !Array.isArray(this.calendar.episodes)) return null;
            const nextEpisode = this.episodeIndex[parseInt(tmdbId) + '|' + parseInt(seasonNumber) + '|' + nextEpNumber] || null;
            
            if (!nextEpisode) return null;
            
            // 获取播出日期（优先使用 air_date_local，其次 display_air_date，最后 air_date）
            const airDate = nextEpisode.air_date_local || nextEpisode.display_air_date || nextEpisode.air_date || '';
            if (!airDate) return null;
            
            // 获取节目级播出时间
            const airTime = task.local_air_time || (task.calendar_info && task.calendar_info.local_air_time) || '';
            let timeMinutes = null;
            if (airTime) {
              const timeMatch = String(airTime).trim().match(/^([0-2]?\d):([0-5]\d)/);
              if (timeMatch) {
                timeMinutes = parseInt(timeMatch[1]) * 60 + parseInt(timeMatch[2]);
              }
            }
            
            return { date: airDate, time: timeMinutes };
          } catch (e) {
            return null;
          }
        },
        // 获取管理视图卡片展示用：总集数（直接来自任务元数据）
        getTaskTotalCount(task) {
          try { return Number((task && task.season_counts && task.season_counts.total_count) || 0); } catch (e) { return 0; }
        },
        // 获取下一个待播集的播出日期和时间显示文本（用于内容管理模式悬停信息）
        // 格式：12-22 23:00 或 23:00 或 12-22
        getTaskNextAirDateTimeDisplayForCalendar(task) {
          try {
            if (!task) return '';
            const nextAir = this.getTaskNextAirDateForSort(task);
            if (!nextAir) {
              // 如果没有下一个待播集的播出日期，只显示播出时间
              return this.getTaskAirTimeDisplay(task);
            }
            
            const airDate = nextAir.date;
            const airTime = task.local_air_time || (task.calendar_info && task.calendar_info.local_air_time) || '';
            
            // 格式化日期为 MM-DD
            let dateStr = '';
            if (airDate) {
              try {
                const dateMatch = airDate.match(/^(\d{4})-(\d{2})-(\d{2})/);
                if (dateMatch) {
                  dateStr = `${dateMatch[2]}-${dateMatch[3]}`;
                } else {
                  dateStr = airDate;
                }
              } catch (e) {
                dateStr = airDate;
              }
            }
            
            // 格式化时间为 HH:MM（只取时间部分，忽略日期偏移）
            let timeStr = '';
            if (airTime) {
              const timeMatch = String(airTime).trim().match(/^([0-2]?\d):([0-5]\d)/);
              if (timeMatch) {
                timeStr = `${timeMatch[1].padStart(2, '0')}:${timeMatch[2]}`;
              }
            }
            
            // 组合显示
            if (dateStr && timeStr) {
              return `${dateStr} ${timeStr}`;
            } else if (dateStr) {
              return dateStr;
            } else if (timeStr) {
              return timeStr;
            }
            
            return '';
          } catch (e) {
            return '';
          }
        },
        // —— 任务列表：类型筛选 ——
        selectTasklistType(type) {
          this.tasklist.selectedType = type;
          try { localStorage.setItem('tasklist_selected_type', type); } catch (e) {}
        },
        tasklistFilterByType(task) {
          try {
            if (!task) return true;
            if (!this.tasklist || !this.tasklist.selectedType || this.tasklist.selectedType === 'all') return true;
            const name = task.taskname || task.task_name || '';
            let contentType = '';
            
            // 优先从任务配置中读取内容类型
            if (task.content_type) {
              contentType = task.content_type;
            } else if (task.calendar_info && task.calendar_info.extracted && task.calendar_info.extracted.content_type) {
              contentType = task.calendar_info.extracted.content_type;
            } else {
              // 如果任务配置中没有，则从 calendar.tasks 中查找
              const t = this.getCalendarTaskForTask(task);
              contentType = (t && t.content_type) || 'other';
            }
            
            return contentType === this.tasklist.selectedType;
          } catch (e) { return true; }
        },
        // 统一的状态筛选逻辑（任务列表与追剧日历共用）
        filterTaskByStatus(task, filterValue) {
          try {
            const filter = filterValue || '';
            if (!filter) return true;
            if (!task) return false;
            const status = this.getTasklistFullStatus(task);
            const progress = this.getTaskProgress ? this.getTaskProgress(task) : null;
            const normalizedProgress = (progress === null || progress === undefined) ? null : Number(progress);
            const seasonCounts = this.getTaskSeasonCounts ? this.getTaskSeasonCounts(task) : null;
            const isCompleted = this.isTaskCompletedByStatusAndProgress(status, normalizedProgress, seasonCounts);
            const isMatched = this.isTaskMatchedWithMetadata(task);
            // 失败任务：分享链接失效且转存尚未完成（口径与总览页「待处理」一致）
            if (filter === 'failed') {
              return this.failedTaskNameSet.has(taskDisplayName(task));
            }
            switch (filter) {
              case 'incomplete':
                return !isCompleted;
              case 'ongoing':
                return normalizedProgress === null || normalizedProgress < 100;
              case 'completed':
                return isCompleted;
              case 'airing':
                return status === '播出中';
              case 'finale':
                return status === '本季终';
              case 'ended':
                return status === '已完结';
              case 'unmatched':
                return !isMatched;
              default:
                return true;
            }
          } catch (e) {
            return true;
          }
        },
        tasklistFilterByStatus(task) {
          return this.filterTaskByStatus(task, this.taskStatusFilter);
        },
        getTasklistFullStatus(task) {
          try {
            if (!task) return '';
            const calTask = this.getCalendarTaskForTask(task);
            const candidates = [
              calTask && calTask.matched_status,
              calTask && calTask.status,
              task.matched_status,
              task.status,
              ((task.calendar_info || {}).match || {}).status,
              ((task.calendar_info || {}).extracted || {}).status
            ];
            for (const val of candidates) {
              if (val && String(val).trim() !== '') {
                return String(val).trim();
              }
            }
            return '';
          } catch (e) {
            return '';
          }
        },
        isTaskMatchedWithMetadata(task) {
          try {
            if (!task) return false;
            const calTask = this.getCalendarTaskForTask(task);
            const candidates = [
              calTask && (calTask.match_tmdb_id || (calTask.match && calTask.match.tmdb_id) || calTask.tmdb_id),
              task.match_tmdb_id,
              (task.match && task.match.tmdb_id),
              ((task.calendar_info || {}).match || {}).tmdb_id,
              task.tmdb_id
            ];
            return candidates.some(id => {
              if (id === null || id === undefined) return false;
              const str = String(id).trim();
              return str !== '';
            });
          } catch (e) {
            return false;
          }
        },
        isTaskCompletedByStatusAndProgress(status, progressValue, seasonCounts) {
          try {
            const finalStatuses = ['本季终', '已完结', '已取消', '已上映'];
            if (!finalStatuses.includes(status)) return false;
            // 总集数已知时与转存引擎同口径：已转存数达到本季总集数才算完成；
            // 已更到最新集但本季未播完（已转/已播=100%）不算，已转存数超过总集数视为脏数据待重算
            if (seasonCounts) {
              const total = Number(seasonCounts.total || 0);
              if (total > 0) {
                const transferred = Number(seasonCounts.transferred || 0);
                return transferred === total;
              }
            }
            if (progressValue === null || progressValue === undefined) return false;
            return Number(progressValue) >= 100;
          } catch (e) {
            return false;
          }
        },
        // 任务列表季号标注：第 2 季起显示「第N季」徽章，区分同名/同剧的多季任务
        getTaskSeasonBadge(task) {
          try {
            if (!task || this.isMovieTask(task)) return '';
            const calTask = this.getCalendarTaskForTask(task) || {};
            const season = Number(
              calTask.task_season_number || task.task_season_number || calTask.latest_season_number || 0
            );
            if (!season || season < 2) return '';
            return `第${season}季`;
          } catch (e) { return ''; }
        },
        // 获取根据当前视图筛选条件过滤后的任务中编号最大的任务
        getLastTaskByCurrentFilter() {
          try {
            if (!this.formData.tasklist || this.formData.tasklist.length === 0) {
              return null;
            }
            
            // 如果当前视图是"全部"，返回所有任务中编号最大的任务
            if (!this.tasklist || !this.tasklist.selectedType || this.tasklist.selectedType === 'all') {
              return this.formData.tasklist[this.formData.tasklist.length - 1];
            }
            
            // 根据当前筛选条件过滤任务
            const filteredTasks = this.formData.tasklist.filter(task => {
              return this.tasklistFilterByType(task);
            });
            
            // 如果没有匹配的任务，返回所有任务中编号最大的任务
            if (filteredTasks.length === 0) {
              return this.formData.tasklist[this.formData.tasklist.length - 1];
            }
            
            // 返回过滤后任务中编号最大的任务（最后一个）
            return filteredTasks[filteredTasks.length - 1];
          } catch (e) {
            // 出错时返回所有任务中编号最大的任务
            return this.formData.tasklist && this.formData.tasklist.length > 0 
              ? this.formData.tasklist[this.formData.tasklist.length - 1] 
              : null;
          }
        },
        // 计算转存进度（已转存/已播出 的百分比，取整），优先使用实时映射
        getTransferProgress(task) {
          try {
            if (!task || !task.season_counts) return 0;
            const transferred = this.getTaskTransferredCount(task);
            const aired = this.getTaskAiredCount(task);
            if (aired <= 0) return 0;
            const pct = Math.floor((transferred / aired) * 100);
            return Math.max(0, Math.min(100, pct));
          } catch (e) { return 0; }
        },
        // 根据节目状态返回徽标颜色类（使用状态名便于直接在CSS中调整颜色）
        getProgressBadgeClass(task) {
          try {
            const status = (task && task.matched_status ? String(task.matched_status) : '').trim();
            if (!status) return '';
            if (status === '本季终') return 'status-finale';
            if (status === '已完结') return 'status-ended';
            // 其他状态：统一用绿色
            return 'status-other';
          } catch (e) {
            return '';
          }
        },
        // 判断资源信息是否为有效内容（排除占位文本）
        getSuggestionResourceContent(suggestion) {
          if (!suggestion) return '';
          let content = (suggestion.content || '').trim();
          if (!content) return '';
          // 统一标点为英文冒号，统一逗号
          const normalized = content
            .replace(/：/g, ':')
            .replace(/，/g, ',')
            .replace(/\s+/g, ' ')
            .trim();
          // 仅在明确的占位文本时视为无信息：
          // 1) 全文就是“大小:-”
          if (/^大小\s*:\s*-$/i.test(normalized)) return '';
          // 2) 完全匹配“类别:xx, 文件类型:yy, 大小:-”这类占位
          if (/^类别\s*:[^,]*,\s*文件类型\s*:[^,]*,\s*大小\s*:\s*-$/i.test(normalized)) return '';
          // 3) 全文就是“链接:”且冒号后无实际内容
          if (/^链接\s*:\s*$/i.test(normalized)) return '';
          return content;
        },
        // 资源搜索结果悬停提示：资源序号、资源信息（有则显示）、分享者信息（获取不到时显示未知）
        getSuggestionHoverTitle(suggestion, index) {
          if (!suggestion) return null;
          // 浏览器原生 title 提示约有 512 字符上限，超长会被截断导致分享者信息丢失
          const TITLE_MAX = 480;
          const CONTENT_MAX = 300;
          const seq = (index != null && index >= 0) ? index + 1 : 0;
          const seqPart = seq > 0 ? `#${seq}` : '';
          const author = (suggestion.share_author_name || '').trim();
          const authorPart = `分享者：${author || '未知'}`;
          const rawContent = this.getSuggestionResourceContent(suggestion);
          const parts = [];
          if (seqPart) parts.push(seqPart);
          if (rawContent) {
            let overhead = 0;
            if (seqPart && authorPart) {
              overhead = seqPart.length + authorPart.length + 4;
            } else if (seqPart) {
              overhead = seqPart.length + 2;
            } else if (authorPart) {
              overhead = authorPart.length + 2;
            }
            const contentBudget = Math.min(
              CONTENT_MAX,
              Math.max(80, TITLE_MAX - overhead)
            );
            const content = rawContent.length > contentBudget
              ? rawContent.slice(0, contentBudget) + '...'
              : rawContent;
            parts.push(content);
          }
          parts.push(authorPart);
          return parts.join('\n\n');
        },
        // 获取插件展示名称（支持别名，仅用于WebUI显示）
        getPluginDisplayName(pluginName) {
          return this.pluginDisplayAliases[pluginName] || pluginName;
        },
        // 获取文件图标类名
        getFileIconClass(fileName, isDir = false) {
          return getFileIconClass(fileName, isDir);
        },
        // 拼音排序辅助函数
        sortTaskNamesByPinyin(taskNames) {
          void this.pinyinReady; // 依赖拼音库加载状态，就绪后自动重排
          return taskNames.sort((a, b) => {
            const aKey = toPinyin(a);
            const bKey = toPinyin(b);
            return aKey > bKey ? 1 : -1;
          });
        },
        // 添加格式化分享链接警告信息的方法
        formatShareUrlBanMessage(message) {
          if (!message) return message;
          
          // 检查是否为可恢复的网络错误或服务端临时错误
          if (message.includes("inner error") || 
              message.includes("request error") ||
              message.includes("网络错误") ||
              message.includes("服务端错误") ||
              message.includes("临时错误")) {
            // 对于可恢复错误，返回null表示不应该设置shareurl_ban
            return null;
          }
          
          if (message.includes("分享者用户封禁链接查看受限") || 
              message.includes("文件涉及违规内容") ||
              message.includes("分享地址已失效") ||
              message.includes("文件不存在")) {
            return "该分享已失效，不可访问";
          } else if (message.includes("好友已取消了分享")) {
            return "该分享已被取消，无法访问";
          } else if (message.includes("文件已被分享者删除") || message === "文件已被分享者删除或文件夹为空") {
            return "该分享已被删除，无法访问";
          } else if (message.includes("分享地址已过期")) {
            return "该分享已过期，无法访问";
          }
          
          return message;
        },
        // 判断分享错误是否为可恢复的网络/服务端临时错误
        isRecoverableShareError(message) {
          if (!message) return false;
          const text = String(message);
          return text.includes("inner error") ||
            text.includes("request error") ||
            text.includes("网络错误") ||
            text.includes("服务端错误") ||
            text.includes("临时错误");
        },
        // 判断分享资源是否已失效（用于资源搜索过滤等场景）
        isInvalidShareError(message) {
          if (!message) return false;
          if (this.isRecoverableShareError(message)) return false;

          const text = String(message);
          const knownFormattedBans = [
            "该分享已失效，不可访问",
            "该分享已过期，无法访问",
            "该分享已被删除，无法访问",
            "该分享已被取消，无法访问",
            "分享不存在"
          ];
          const formatted = this.formatShareUrlBanMessage(text);
          if (formatted && knownFormattedBans.includes(formatted)) {
            return true;
          }
          for (const term of knownFormattedBans) {
            if (text.includes(term)) return true;
          }

          const rawInvalidTerms = [
            "分享者用户封禁链接查看受限",
            "好友已取消了分享",
            "文件已被分享者删除",
            "文件不存在",
            "文件夹为空",
            "分享地址已失效",
            "分享地址已过期",
            "文件涉及违规内容",
            "文件已被分享者删除或文件夹为空",
            "分享为空",
            "分享不存在",
            "提取链接参数失败"
          ];
          return rawInvalidTerms.some(term => text.includes(term));
        },

        // 追剧日历相关方法
        // 加载追剧日历数据
        async loadCalendarData() {
          if (this.calendar.hasLoaded) return;
          
          try {
            console.log('开始加载追剧日历数据...');
            
            // 直接加载任务信息（本地数据，无需缓存）
            const tasksResponse = await axios.get('/api/calendar/tasks');
            console.log('任务信息响应:', tasksResponse.data);
            
            if (tasksResponse.data.success) {
              this.setCalendarTasks(tasksResponse.data.data.tasks);
              // 规范化并排序内容类型：tv、anime、variety、documentary、other（其他始终最后）
              const rawTypes = tasksResponse.data.data.content_types || [];
              this.updateContentTypes(rawTypes);
              this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);

              // 从任务列表页面接口读取最近转存文件，构建进度映射
              try {
                const latestRes = await axios.get('/task_latest_info');
                if (latestRes.data && latestRes.data.success) {
                  const latestFiles = latestRes.data.data.latest_files || {};
                  // 同步到任务面板缓存，避免重复请求
                  this.taskLatestFiles = latestFiles;
                  // 构建映射
                  this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(latestFiles);
                  this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks, this.calendar.progressByTaskName);
                } else {
                  this.calendar.progressByTaskName = {};
                  this.calendar.progressByShowName = {};
                }
              } catch (e) {
                console.warn('读取任务最近转存文件失败:', e);
                this.calendar.progressByTaskName = {};
                this.calendar.progressByShowName = {};
              }

              // 读取持久化的内容类型选择并校验有效性
              try {
                const savedType = localStorage.getItem('calendar_selected_type') || 'all';
                const validTypes = ['all', ...this.calendar.contentTypes];
                if (validTypes.includes(savedType)) {
                  this.calendar.selectedType = savedType;
                } else {
                  this.calendar.selectedType = 'all';
                }
              } catch (e) {
                this.calendar.selectedType = 'all';
              }
              // 读取管理模式持久化（支持三态记忆：管理/海报/月历）
              try {
                const savedManage = localStorage.getItem('calendar_manage_mode');
                if (savedManage === 'true') {
                  this.calendar.manageMode = true;
                } else if (savedManage === 'false') {
                  this.calendar.manageMode = false;
                }
              } catch (e) {}
              
              console.log('任务数据:', this.calendar.tasks);
              console.log('内容类型:', this.calendar.contentTypes);
              
              // 首屏只读服务端本地缓存，不在打开页面时打 TMDB
              await this.loadCalendarEpisodesLocal();
              // 同步加载今日更新数据
              try { await this.loadTodayUpdatesLocal(); } catch (e) {}
              // 启动后台轻量监听，近实时发现“最近转存文件”变化
              this.startCalendarAutoWatch();
              
              this.calendar.hasLoaded = true;
              
              // 初始化日期数据
              this.initializeCalendarDates();
            } else {
              this.calendar.error = tasksResponse.data.message;
              console.error('加载任务信息失败:', tasksResponse.data.message);
            }
          } catch (error) {
            this.calendar.error = '加载追剧日历数据失败';
            console.error('加载追剧日历数据失败:', error);
          }
        },

        // 切换内容管理模式
        toggleCalendarManageMode() {
          this.calendar.manageMode = !this.calendar.manageMode;
          try {
            localStorage.setItem('calendar_manage_mode', this.calendar.manageMode ? 'true' : 'false');
          } catch (e) {}
          // 进入或退出管理模式时触发布局重算
          this.calendar.layoutTick = Date.now();
        },

        // 将任务转为与海报视图一致的episode-like对象：优先使用后端返回的匹配海报
        getTaskPosterLikeEpisode(task) {
          const show = (task && task.show_name) ? String(task.show_name).trim() : '';
          // 1) 后端提供的 matched_poster_local_path（真实匹配结果）
          let poster = (task && task.matched_poster_local_path) || '';
          // 2) 若无，则根据 show_name 在已加载episodes中兜底
          if (!poster && show && this.posterByShowName && this.posterByShowName[show]) {
            poster = this.posterByShowName[show];
          }
          // 3) 仍无则使用任务自身字段或默认逻辑
          if (!poster) {
            poster = (task && task.poster_local_path) || '';
          }
          return {
            poster_local_path: poster,
            task_info: { task_name: task && task.task_name, content_type: task && task.content_type },
            show_name: task && task.show_name
          };
        },

        // 内容类型中文名
        getContentTypeCN(type) {
          const map = { tv: '剧集', anime: '动画', variety: '综艺', documentary: '纪录片', movie: '电影', other: '其他' };
          return map[type] || '其他';
        },

        // 基于最近转存文件构建：task_name -> { episode_number, air_date }
        buildProgressByTaskNameFromLatestFiles(latestFiles) {
          const result = {};
          if (!latestFiles || typeof latestFiles !== 'object') return result;
          const patterns = [
            /S(\d{1,2})E(\d{1,3})/i, // S01E01
            /E(\d{1,3})/i,            // E01
            /第(\d{1,3})集/,           // 第1集
            /第(\d{1,3})期/,           // 第1期（综艺）
            /(\d{1,3})集/,            // 1集
            /(\d{1,3})期/,            // 1期
          ];
          const datePatterns = [
            /(\d{4})-(\d{1,2})-(\d{1,2})/,   // 2025-01-01
            /(\d{4})\/(\d{1,2})\/(\d{1,2})/,
            /(\d{4})\.(\d{1,2})\.(\d{1,2})/,
          ];
          const parseOne = (txt) => {
            if (!txt) return null;
            
            // 特殊处理：检测"日期 连接符 第x期"格式，优先使用日期
            // 支持各种连接符号：空格、-、_、.、/等
            const dateEpisodePatterns = [
              /(\d{4})-(\d{1,2})-(\d{1,2})\s*[-\s_\.\/]\s*第(\d{1,3})期/,  // 2025-09-08 - 第128期, 2025-09-08 第128期, 2025-09-08_第128期, 2025-09-08.第128期
              /(\d{4})\/(\d{1,2})\/(\d{1,2})\s*[-\s_\.\/]\s*第(\d{1,3})期/,   // 2025/09/08 - 第128期, 2025/09/08 第128期, 2025/09/08_第128期, 2025/09/08.第128期
              /(\d{4})\.(\d{1,2})\.(\d{1,2})\s*[-\s_\.\/]\s*第(\d{1,3})期/,  // 2025.09.08 - 第128期, 2025.09.08 第128期, 2025.09.08_第128期, 2025.09.08.第128期
            ];
            
            for (const pattern of dateEpisodePatterns) {
              const match = String(txt).match(pattern);
              if (match) {
                const y = match[1];
                const mm = String(match[2]).padStart(2, '0');
                const dd = String(match[3]).padStart(2, '0');
                return { episode_number: null, air_date: `${y}-${mm}-${dd}` };
              }
            }
            
            // 原有的逻辑：先尝试提取集数信息
            for (const re of patterns) {
              const m = String(txt).match(re);
              if (m) {
                if (/S\d+E\d+/i.test(m[0])) {
                  return { episode_number: parseInt(m[2]), air_date: null };
                }
                return { episode_number: parseInt(m[1]), air_date: null };
              }
            }

            // 整串为纯数字时视为集号（与后端 TaskExtractor 一致，如 29 → 第 29 集）
            const stem = String(txt).trim();
            if (/^\d{1,4}$/.test(stem)) {
              const n = parseInt(stem, 10);
              if (n >= 1 && n <= 9999) {
                return { episode_number: n, air_date: null };
              }
            }

            // 最后尝试提取日期信息
            for (const re of datePatterns) {
              const m = String(txt).match(re);
              if (m) {
                const y = m[1];
                const mm = String(m[2]).padStart(2, '0');
                const dd = String(m[3]).padStart(2, '0');
                return { episode_number: null, air_date: `${y}-${mm}-${dd}` };
              }
            }
            return null;
          };
          Object.keys(latestFiles || {}).forEach(taskName => {
            if (taskName && taskName !== '__calendar_shows__' && taskName !== '__calendar_tmdb_ids__') {
              const parsed = parseOne(latestFiles[taskName]);
              if (parsed && (parsed.episode_number != null || parsed.air_date)) {
                result[taskName] = parsed;
              }
            }
          });
          return result;
        },

        // 基于任务列表信息构建：show_name -> 任务进度（同一剧取更大集号或更晚日期）
        buildProgressByShowNameFromTasks(tasks, progressByTaskName) {
          const result = {};
          if (!Array.isArray(tasks)) return result;
          const pickNewer = (a, b) => {
            if (!a) return b; if (!b) return a;
            if (a.episode_number != null && b.episode_number != null) {
              return b.episode_number > a.episode_number ? b : a;
            }
            if (a.episode_number != null) return a;
            if (b.episode_number != null) return b;
            if ((b.air_date || '') > (a.air_date || '')) return b; return a;
          };
          tasks.forEach(t => {
            const tname = t.task_name;
            const sname = t.show_name;
            const path = this.getTaskSavePath(t);
            const identity = taskIdentity(t, path);
            const prog = identity && Object.hasOwn(this.taskLatestFiles || {}, identity)
              ? progressByTaskName[identity]
              : (path && progressByTaskName[path]) || progressByTaskName[tname];
            if (sname && prog) {
              result[sname] = pickNewer(result[sname], prog);
            }
          });
          return result;
        },
        
        // 加载本地剧集数据；如无则 bootstrap 一次再读（不在打开页面时逐个打 TMDB）
        async loadCalendarEpisodesLocal() {
          const tryReadLocal = async () => {
            const res = await axios.get('/api/calendar/episodes_local');
            if (res.data && res.data.success) {
              this.calendar.episodes = res.data.data.episodes || [];
              // 建立按 tmdb_id 缓存 content_type 的映射（性能优化：避免为每集重复查询）
              // 策略：1. 优先使用 episode.task_info.content_type（后端已注入）
              //       2. 其次从任务列表中按 tmdb_id 查找（批量建立，避免重复）
              //       3. 最后才回退到按名称匹配（仅作为兜底）
              this.calendar.contentTypeByTmdbId = {};
              const processedTmdbIds = new Set(); // 记录已处理的 tmdb_id，避免重复处理
              this.calendar.episodes.forEach(episode => {
                if (episode.tmdb_id) {
                  const tmdbId = String(episode.tmdb_id);
                  // 如果该 tmdb_id 已经处理过，跳过
                  if (processedTmdbIds.has(tmdbId)) {
                    return;
                  }
                  
                  // 优先使用 episode.task_info.content_type（后端已注入）
                  if (episode.task_info && episode.task_info.content_type) {
                    this.calendar.contentTypeByTmdbId[tmdbId] = episode.task_info.content_type;
                    processedTmdbIds.add(tmdbId);
                    return;
                  }
                  
                  // 从任务列表中按 tmdb_id 查找（批量建立，避免重复）
                  if (this.calendar.tasks && Array.isArray(this.calendar.tasks)) {
                    const matchedTask = this.taskIndexByTmdbId[String(tmdbId)];
                    if (matchedTask) {
                      this.calendar.contentTypeByTmdbId[tmdbId] = matchedTask.content_type || 'other';
                      processedTmdbIds.add(tmdbId);
                      return;
                    }
                  }
                  
                  // 最后才回退到按名称匹配（仅作为兜底，但标记为已处理，避免重复）
                  processedTmdbIds.add(tmdbId);
                }
              });
              return this.calendar.episodes.length;
            }
            return 0;
          };

          let count = await tryReadLocal();
          if (count > 0) return;

          try {
            await axios.post('/api/calendar/bootstrap');
          } catch (e) {
            console.warn('bootstrap 失败:', e);
          }

          await tryReadLocal();
        },
        
        // 初始化日历日期数据
        initializeCalendarDates() {
          this.updateWeekDates();
          this.updateMonthWeeks();
        },
        
        // 更新周视图日期
        updateWeekDates() {
          const today = new Date();
          const currentDay = new Date(this.calendar.currentDate);
          
          // 固定显示一周 7 天（窄屏下海报列与日期导航横向滚动）
          const maxColumns = 7;

          // 从当前日期开始，向后扩展日期范围（今天始终在第一列）
          const startDate = new Date(currentDay);
          
          this.calendar.weekDates = [];
          for (let i = 0; i < maxColumns; i++) {
            const date = new Date(startDate);
            date.setDate(startDate.getDate() + i);
            
            const isToday = date.toDateString() === today.toDateString();
            const dayOfWeek = date.getDay();
            const weekdayNames = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
            const weekday = weekdayNames[dayOfWeek];
            const day = date.getDate().toString().padStart(2, '0');
            
            this.calendar.weekDates.push({
              date: this.formatDateToYYYYMMDD(date),
              weekday: isToday ? '今天' : weekday,
              day: `${(date.getMonth() + 1).toString().padStart(2, '0')}/${day}`,
              isToday: isToday
            });
          }
        },
        
        // 更新月视图周数据
        updateMonthWeeks() {
          const currentDay = new Date(this.calendar.currentDate);
          const year = currentDay.getFullYear();
          const month = currentDay.getMonth();
          
          const firstDay = new Date(year, month, 1);
          const lastDay = new Date(year, month + 1, 0);
          const firstDayOfWeek = firstDay.getDay() || 7; // 转换为周一到周日（1-7）
          
          const weeks = [];
          let currentWeek = [];
          
          // 添加上个月的日期
          for (let i = firstDayOfWeek - 1; i > 0; i--) {
            const date = new Date(year, month, 1 - i);
            currentWeek.push({
              date: this.formatDateToYYYYMMDD(date),
              dayNumber: date.getDate(),
              isCurrentMonth: false,
              isToday: false,
              episodes: []
            });
          }
          
          // 添加当前月的日期
          for (let day = 1; day <= lastDay.getDate(); day++) {
            const date = new Date(year, month, day);
            const isToday = date.toDateString() === new Date().toDateString();
            
            currentWeek.push({
              date: this.formatDateToYYYYMMDD(date),
              dayNumber: day,
              isCurrentMonth: true,
              isToday: isToday,
              episodes: this.getEpisodesByDate(this.formatDateToYYYYMMDD(date))
            });
            
            if (currentWeek.length === 7) {
              weeks.push({
                weekIndex: weeks.length,
                days: currentWeek
              });
              currentWeek = [];
            }
          }
          
          // 添加下个月的日期
          if (currentWeek.length > 0) {
            for (let day = 1; currentWeek.length < 7; day++) {
              const date = new Date(year, month + 1, day);
                          currentWeek.push({
              date: this.formatDateToYYYYMMDD(date),
              dayNumber: date.getDate(),
              isCurrentMonth: false,
              isToday: false,
              episodes: []
            });
            }
            weeks.push({
              weekIndex: weeks.length,
              days: currentWeek
            });
          }
          
          this.calendar.monthWeeks = weeks;
        },
        
        // 根据日期获取剧集
        getEpisodesByDate(date) {
          void this.pinyinReady; // 依赖拼音库加载状态，就绪后自动重排
          // 从已加载的剧集中筛选指定日期的剧集
          if (!this.calendar.episodes || this.calendar.episodes.length === 0) {
            return [];
          }
          
          // 先进行基础筛选
          let filteredEpisodes = this.calendar.episodes.filter(episode => {
            // 类型筛选：优先使用 episode.task_info.content_type 或缓存，避免为每集都调用 getCalendarTaskForEpisode
            if (this.calendar.selectedType !== 'all') {
              let episodeContentType = 'other';
              // 1. 优先使用 episode.task_info.content_type（后端已注入）
              if (episode.task_info && episode.task_info.content_type) {
                episodeContentType = episode.task_info.content_type;
              } 
              // 2. 其次从缓存中获取（按 tmdb_id 缓存，同一剧集只需查询一次）
              else if (episode.tmdb_id) {
                const cachedType = this.calendar.contentTypeByTmdbId[String(episode.tmdb_id)];
                if (cachedType) {
                  episodeContentType = cachedType;
                } else {
                  // 缓存未命中，查找任务并更新缓存（仅查找一次）
                  const matchedTask = this.getCalendarTaskForEpisode(episode);
                  if (matchedTask) {
                    episodeContentType = matchedTask.content_type || 'other';
                    // 更新缓存，供后续集使用
                    this.calendar.contentTypeByTmdbId[String(episode.tmdb_id)] = episodeContentType;
                  }
                }
              }
              
              if (episodeContentType !== this.calendar.selectedType) {
                return false;
              }
            }
            
            // 名称筛选：检查剧集名称
            if (this.calendar.nameFilter && this.calendar.nameFilter.trim() !== '') {
              const nameFilter = this.calendar.nameFilter.toLowerCase();
              const showName = (episode.show_name || '').toLowerCase();
              if (!showName.includes(nameFilter)) {
                return false;
              }
            }
            
            // 任务筛选和状态筛选：只有在需要完整任务对象时才调用 getCalendarTaskForEpisode
            let matchedTask = null;
            if (this.calendar.taskFilter && this.calendar.taskFilter.trim() !== '') {
              matchedTask = this.getCalendarTaskForEpisode(episode);
              const taskName = matchedTask ? (matchedTask.task_name || matchedTask.taskname || '') : '';
              if (taskName !== this.calendar.taskFilter) {
                return false;
              }
            }

            // 状态筛选：复用任务列表逻辑
            if (this.calendar.statusFilter && this.calendar.statusFilter.trim() !== '') {
              if (!matchedTask) {
                matchedTask = this.getCalendarTaskForEpisode(episode);
              }
              if (!this.filterTaskByStatus(matchedTask, this.calendar.statusFilter)) {
                return false;
              }
            }
            
            // 优先使用 display_air_date（根据 calendar_timezone_mode 设置），否则使用 air_date
            const episodeDate = episode.display_air_date || episode.air_date || '';
            return episodeDate === date;
          });
          
          // 如果启用了合并集功能，则进行合并处理
          let result = this.calendar.mergeEpisodes
            ? this.mergeEpisodesByShow(filteredEpisodes)
            : filteredEpisodes;

          // 根据排序选项进行排序
          try {
            const sortBy = this.calendar.sortBy || 'name';
            const sortOrder = this.calendar.sortOrder || 'asc';
            const factor = sortOrder === 'desc' ? -1 : 1;
            
            result = result.slice().sort((a, b) => {
              if (sortBy === 'name') {
                // 按节目名称拼音排序
                const an = (a && a.show_name) ? String(a.show_name) : '';
                const bn = (b && b.show_name) ? String(b.show_name) : '';
                const ak = toPinyin(an);
                const bk = toPinyin(bn);
                if (ak === bk) return 0;
                return ak > bk ? 1 : -1;
              } else if (sortBy === 'airtime') {
                // 按播出时间排序
                // 获取播出日期和时间
                const getAirDateTime = (ep) => {
                  const airDate = ep.display_air_date || ep.air_date || '';
                  const airTime = ep.local_air_time || '';
                  // 解析时间（HH:MM）
                  let timeMinutes = null;
                  if (airTime) {
                    const timeMatch = String(airTime).trim().match(/^([0-2]?\d):([0-5]\d)/);
                    if (timeMatch) {
                      timeMinutes = parseInt(timeMatch[1]) * 60 + parseInt(timeMatch[2]);
                    }
                  }
                  return { date: airDate, time: timeMinutes };
                };
                
                const aAir = getAirDateTime(a);
                const bAir = getAirDateTime(b);
                
                // 没有播出时间的节目始终排在最末
                const aHasDate = !!aAir.date;
                const bHasDate = !!bAir.date;
                if (aHasDate !== bHasDate) {
                  return aHasDate ? -1 : 1; // 有日期的排在前面
                }
                
                // 都没有日期时，退回节目名称排序
                if (!aHasDate && !bHasDate) {
                  const an = (a && a.show_name) ? String(a.show_name) : '';
                  const bn = (b && b.show_name) ? String(b.show_name) : '';
                  const ak = toPinyin(an);
                  const bk = toPinyin(bn);
                  if (ak === bk) return 0;
                  return ak > bk ? 1 : -1;
                }
                
                // 都有日期时，先按日期排序
                if (aAir.date !== bAir.date) {
                  return aAir.date > bAir.date ? 1 : -1;
                }
                
                // 日期相同时，按时间排序
                if (aAir.time !== null && bAir.time !== null) {
                  if (aAir.time !== bAir.time) {
                    return aAir.time > bAir.time ? 1 : -1;
                  }
                } else if (aAir.time !== null) {
                  return -1; // a有时间，b没有，a排在前面
                } else if (bAir.time !== null) {
                  return 1; // b有时间，a没有，b排在前面
                }
                
                // 时间也相同时，同一节目内的多集按集号排序
                if (a.show_name === b.show_name) {
                  const aEpNum = parseInt(a.episode_number || 0);
                  const bEpNum = parseInt(b.episode_number || 0);
                  if (aEpNum !== bEpNum) {
                    return aEpNum > bEpNum ? 1 : -1;
                  }
                }
                
                // 最后按节目名称排序
                const an = (a && a.show_name) ? String(a.show_name) : '';
                const bn = (b && b.show_name) ? String(b.show_name) : '';
                const ak = toPinyin(an);
                const bk = toPinyin(bn);
                if (ak === bk) return 0;
                return ak > bk ? 1 : -1;
              }
              return 0;
            });
            
            // 应用升降序
            if (sortOrder === 'desc') {
              result.reverse();
            }
          } catch (e) {
            console.error('排序失败:', e);
          }

          return result;
        },
        
        // 根据剧集对象查找对应的任务（优先使用 task_info / tmdb_id，最后才回退到名称匹配）
        getCalendarTaskForEpisode(episode) {
          try {
            if (!episode || !this.calendar || !Array.isArray(this.calendar.tasks)) return null;
            
            // 1. 优先根据后端注入的 task_info.task_name 精确匹配任务
            const taskInfo = episode.task_info || {};
            const taskNameFromInfo = (taskInfo.task_name || taskInfo.taskname || '').trim();
            if (taskNameFromInfo) {
              const exactByName = this.getCalendarTaskByName(taskNameFromInfo);
              if (exactByName) return exactByName;
            }
            
            // 2. 其次根据 tmdb_id 与任务中的 calendar_info.match.tmdb_id 进行匹配
            const tmdbId = episode.tmdb_id;
            if (tmdbId) {
              const byTmdb = this.taskIndexByTmdbId[String(tmdbId)];
              if (byTmdb) return byTmdb;
            }
            
            // 3. 兜底：回退到按节目名称匹配（与旧逻辑保持兼容）
            return this.findTaskByShowName(episode.show_name);
          } catch (e) {
            return null;
          }
        },
        
        // 根据剧集名称查找对应的任务（名称级别匹配，可能存在同名冲突，仅作兜底使用）
        findTaskByShowName(showName) {
          if (!this.calendar.tasks || !showName) return null;
          
          // 首先尝试精确匹配
          let matchedTask = this.calendar.tasks.find(task => 
            task.show_name === showName || 
            task.matched_show_name === showName
          );
          
          if (matchedTask) return matchedTask;
          
          // 如果精确匹配失败，尝试模糊匹配
          matchedTask = this.calendar.tasks.find(task => 
            (task.show_name && task.show_name.includes(showName)) ||
            (task.matched_show_name && task.matched_show_name.includes(showName))
          );
          
          return matchedTask || null;
        },
        // 判断剧集是否为 finale 集（支持合并集）
        isFinaleEpisode(episode) {
          try {
            if (!episode) return false;
            // 合并集：检查任一原始集是否 finale
            if (episode.is_merged && Array.isArray(episode.original_episodes) && episode.original_episodes.length > 0) {
              return episode.original_episodes.some(ep => {
                const t = String((ep && (ep.type || ep.ep_type || ep.episode_type)) || '').toLowerCase();
                return t.includes('finale');
              });
            }
            // 单集：直接检查类型字段
            const tp = String((episode.type || episode.ep_type || episode.episode_type || '')).toLowerCase();
            return tp.includes('finale');
          } catch (e) {
            return false;
          }
        },
        // 获取需要在 finale 集显示的节目状态文案
        getEpisodeFinaleStatus(episode) {
          try {
            if (!this.isFinaleEpisode(episode)) return '';
            const task = this.getCalendarTaskForEpisode(episode);
            const status = task && task.matched_status ? String(task.matched_status).trim() : '';
            // 规范：若节目为“已完结/已取消”，则在 finale 集显示对应状态；否则显示“本季终”
            if (status === '已完结' || status === '已取消') return status;
            return '本季终';
          } catch (e) {
            return '';
          }
        },
        // 返回用于悬停提示的 文本：剧名 或 剧名 · 状态
        getEpisodeShowTitleWithStatus(episode) {
          try {
            const name = this.getEpisodeShowName(episode);
            const status = this.getEpisodeFinaleStatus(episode);
            return status ? `${name} · ${status}` : name;
          } catch (e) {
            return (episode && (episode.show_name || episode.name || episode.title)) || '';
          }
        },
        
        // 合并同一天同一节目的多集
        mergeEpisodesByShow(episodes) {
          if (!episodes || episodes.length === 0) {
            return [];
          }
          
          // 按节目名称和任务信息分组
          const groupedEpisodes = {};
          
          episodes.forEach(episode => {
            // 验证episode对象的基本结构
            if (!episode || typeof episode !== 'object') {
              return;
            }
            
            // 创建唯一键：节目名称 + 任务名称 + 季数
            const showName = episode.show_name || 'unknown';
            const taskName = (episode.task_info && episode.task_info.task_name) ? episode.task_info.task_name : 'unknown';
            const seasonNumber = episode.season_number || 1;
            
            // 清理键值，防止特殊字符导致问题
            const cleanShowName = String(showName).replace(/[^a-zA-Z0-9\u4e00-\u9fa5]/g, '_');
            const cleanTaskName = String(taskName).replace(/[^a-zA-Z0-9\u4e00-\u9fa5]/g, '_');
            const showKey = `${cleanShowName}_${cleanTaskName}_${seasonNumber}`;
            
            if (!groupedEpisodes[showKey]) {
              groupedEpisodes[showKey] = [];
            }
            groupedEpisodes[showKey].push(episode);
          });
          
          // 对每个分组进行合并处理
          const mergedEpisodes = [];
          
          Object.values(groupedEpisodes).forEach(episodeGroup => {
            if (episodeGroup.length === 1) {
              // 只有一集，直接添加
              mergedEpisodes.push(episodeGroup[0]);
            } else {
              // 多集，进行合并
              const mergedEpisode = this.createMergedEpisode(episodeGroup);
              mergedEpisodes.push(mergedEpisode);
            }
          });
          
          return mergedEpisodes;
        },
        
        // 创建合并后的剧集对象
        createMergedEpisode(episodeGroup) {
          // 按集数排序
          episodeGroup.sort((a, b) => {
            const episodeA = parseInt(a.episode_number) || 0;
            const episodeB = parseInt(b.episode_number) || 0;
            return episodeA - episodeB;
          });
          
          // 使用最后一集的数据作为基础
          const baseEpisode = episodeGroup[episodeGroup.length - 1];
          const firstEpisode = episodeGroup[0];
          const lastEpisode = episodeGroup[episodeGroup.length - 1];
          
          // 创建合并后的剧集对象
          const mergedEpisode = {
            ...baseEpisode,
            // 合并集数显示
            episode_number: this.formatMergedEpisodeNumbers(episodeGroup),
            // 合并集数范围（用于显示）
            episode_range: {
              start: parseInt(firstEpisode.episode_number) || 0,
              end: parseInt(lastEpisode.episode_number) || 0,
              count: episodeGroup.length
            },
            // 标记为合并集
            is_merged: true,
            // 原始剧集列表（用于调试或其他用途）
            original_episodes: episodeGroup
          };
          
          return mergedEpisode;
        },
        
        // 格式化合并集数显示
        formatMergedEpisodeNumbers(episodeGroup) {
          if (!episodeGroup || episodeGroup.length === 0) {
            return '';
          }
          
          if (episodeGroup.length === 1) {
            return episodeGroup[0].episode_number || '';
          }
          
          const firstEpisode = parseInt(episodeGroup[0].episode_number) || 0;
          const lastEpisode = parseInt(episodeGroup[episodeGroup.length - 1].episode_number) || 0;
          const seasonNumber = parseInt(episodeGroup[0].season_number) || 1;
          
          // 确保集数和季数都是有效的数字
          if (isNaN(firstEpisode) || isNaN(lastEpisode) || isNaN(seasonNumber)) {
            return episodeGroup[0].episode_number || '';
          }
          
          if (firstEpisode === lastEpisode) {
            return `S${String(seasonNumber).padStart(2, '0')}E${String(firstEpisode).padStart(2, '0')}`;
          } else {
            return `S${String(seasonNumber).padStart(2, '0')}E${String(firstEpisode).padStart(2, '0')}-E${String(lastEpisode).padStart(2, '0')}`;
          }
        },
        
        // 获取内容类型显示名称
        getContentTypeDisplayName(type) {
          const typeNames = {
            'all': '全部',
            'tv': '剧集',
            'anime': '动画',
            'variety': '综艺',
            'documentary': '纪录片',
            'movie': '电影',
            'other': '其他'
          };
          return typeNames[type] || type;
        },
        
        // 缓存管理方法
        
        
        
        
        // 增量刷新追剧日历数据：只刷新当前匹配季的元数据（不刷新 TMDB 最新季）
        // 可选传入限定 tmdb_id 列表，仅刷新指定节目
        // onlyTmdbIds: 指定节目，allowFullRefresh: 仅显式同意时才全量刷新，isAutoRefresh: 是否为自动刷新（影响日志级别），isBatchRefresh: 是否为批量刷新（影响日志输出）
        async refreshCalendarData(onlyTmdbIds = null, allowFullRefresh = false, isAutoRefresh = false, isBatchRefresh = false, isEditMetadataRefresh = false) {
          try {
            if (this.calendar.refreshing) {
              // 如果正在刷新中，给用户提示（仅手动刷新时）
              if (!isAutoRefresh) {
                this.showToast('刷新正在进行中，请稍候');
              }
              return;
            }
            this.calendar.refreshing = true;
            const tasklist = (this.formData && this.formData.tasklist) ? this.formData.tasklist : [];
            // 同一节目的多个任务各有自己的季，按 (tmdb_id, season) 刷新，不能只留最后一个任务的季。
            const seasonPairs = [];
            const seenPairs = new Set();
            const addSeasonPair = (tid, sn) => {
              const id = Number(tid);
              const season = Number(sn);
              if (!id || !season) return;
              const key = id + ':' + season;
              if (seenPairs.has(key)) return;
              seenPairs.add(key);
              seasonPairs.push({ id, season });
            };
            try {
              (this.calendar.tasks || []).forEach(t => {
                addSeasonPair(t.match_tmdb_id, t.matched_latest_season_number);
              });
            } catch (e) {}
            tasklist.forEach(t => {
              try {
                const cal = (t && t.calendar_info) ? t.calendar_info : {};
                const match = cal.match || {};
                addSeasonPair(match.tmdb_id, match.latest_season_number);
              } catch (e) {}
            });

            const requestedIds = Array.isArray(onlyTmdbIds) && onlyTmdbIds.length
              ? onlyTmdbIds.map(v => Number(v)).filter(Boolean)
              : null;
            const refreshPairs = requestedIds
              ? seasonPairs.filter(pair => requestedIds.includes(pair.id))
              : (allowFullRefresh ? seasonPairs : []);
            const idsToRefresh = Array.from(new Set(refreshPairs.map(pair => pair.id)));

            if (!refreshPairs.length) {
              // 未授权全量且未指定节目，直接跳过
              if (!isAutoRefresh) {
                this.showToast('没有可刷新的节目数据');
              }
              // 提前返回时也要重置刷新状态
              this.calendar.refreshing = false;
              return;
            }

            // 如果不是自动刷新，显示开始提示
            if (!isAutoRefresh) {
              this.showToast(`正在刷新追剧日历，共 ${idsToRefresh.length} 个节目`);
            }

            // 批量刷新时输出整体开始日志
            if (isBatchRefresh) {
              try {
                await axios.post('/api/calendar/log_batch_refresh_start');
              } catch (e) {
                // 忽略日志记录失败
              }
            }

            let successCount = 0;
            let failCount = 0;
            const failedShows = new Set();
            const okShows = new Set();
            for (const pair of refreshPairs) {
              try {
                await axios.get('/api/calendar/refresh_season', { 
                  params: { 
                    tmdb_id: pair.id, 
                    season_number: pair.season,
                    is_auto_refresh: isAutoRefresh ? 'true' : 'false',
                    is_batch_refresh: isBatchRefresh ? 'true' : 'false',
                    is_edit_metadata_refresh: isEditMetadataRefresh ? 'true' : 'false'
                  } 
                });
                if (!failedShows.has(pair.id)) okShows.add(pair.id);
              } catch (e) {
                console.warn('refresh season 失败:', pair.id, pair.season, e);
                failedShows.add(pair.id);
                okShows.delete(pair.id);
              }
            }
            successCount = okShows.size;
            failCount = failedShows.size;
            
            // 批量刷新时输出整体结束日志
            if (isBatchRefresh) {
              try {
                await axios.post('/api/calendar/log_batch_refresh_end');
              } catch (e) {
                // 忽略日志记录失败
              }
            }
            
            // 重新加载任务数据，确保内容管理页面能热更新
            try {
              const tasksResponse = await axios.get('/api/calendar/tasks');
              if (tasksResponse.data.success) {
                this.setCalendarTasks(tasksResponse.data.data.tasks);
                this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                // 重新构建进度映射
                this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                
                // 重新计算内容类型，确保类型按钮能热更新
                const rawTypes = tasksResponse.data.data.content_types || [];
                this.updateContentTypes(rawTypes);
              }
            } catch (e) {}
            
            // 刷新内存数据，不清空缓存键，直接本地读取覆盖
            await this.loadCalendarEpisodesLocal();
            // 热更新当前视图（不打断用户操作）
            this.initializeCalendarDates();
            // 并行刷新今日更新数据，确保当日更新标识正常显示
            try { await this.loadTodayUpdatesLocal(); } catch (e) {}
            // 如果不是自动刷新，显示完成提示
            if (!isAutoRefresh) {
              if (failCount === 0) {
                this.showToast(`追剧日历刷新成功，共 ${successCount} 个节目`);
              } else if (successCount > 0) {
                this.showToast(`追剧日历刷新完成，${successCount} 个节目成功，${failCount} 个节目失败`);
              } else {
                this.showToast(`追剧日历刷新失败，共 ${failCount} 个节目`);
              }
            }
          } catch (error) {
            console.warn('增量刷新失败:', error);
            // 如果不是自动刷新，显示错误提示
            if (!isAutoRefresh) {
              this.showToast('追剧日历刷新失败：' + (error.response?.data?.message || error.message || '未知错误'));
            }
          } finally {
            this.calendar.refreshing = false;
          }
        },
        
        // 刷新单集或合并集的元数据（海报视图使用）
        async refreshEpisodeMetadata(episode) {
          try {
            if (!episode || !episode.tmdb_id || !episode.season_number) {
              console.warn('刷新单集元数据失败：缺少必要参数', episode);
              return;
            }
            
            // 检查是否为合并集
            if (episode.is_merged && episode.original_episodes && episode.original_episodes.length > 0) {
              // 合并集：使用批量接口，一次刷新所有原始集
              const episodeNumbers = (episode.original_episodes || []).map(ep => ep.episode_number).filter(Boolean);
              const response = await axios.get('/api/calendar/refresh_episodes_batch', {
                params: {
                  tmdb_id: episode.tmdb_id,
                  season_number: episode.season_number,
                  episode_numbers: episodeNumbers.join(',')
                }
              });
              
              const showName = episode.show_name || '未知剧集';
              const seasonNumber = episode.season_number;
              const episodeRange = this.formatEpisodeRange(episodeNumbers);
              
              if (response.data.success) {
                this.showToast(response.data.message || `《${showName}》第 ${seasonNumber} 季 · ${episodeRange}刷新成功`);
              } else {
                this.showToast(response.data.message || `《${showName}》第 ${seasonNumber} 季 · ${episodeRange}刷新失败`);
              }
              
            } else {
              // 单集：直接刷新
              if (!episode.episode_number) {
                console.warn('单集缺少集号参数', episode);
                this.showToast('缺少集号信息');
                return;
              }
              
              const response = await axios.get('/api/calendar/refresh_episode', {
                params: {
                  tmdb_id: episode.tmdb_id,
                  season_number: episode.season_number,
                  episode_number: episode.episode_number
                }
              });
              
              if (response.data.success) {
                this.showToast(response.data.message || '单集刷新成功');
              } else {
                this.showToast(response.data.message || '单集刷新失败');
              }
            }
            
            // 仅刷新任务与本地剧集数据缓存，不触发季级刷新
            try { await this.loadTasklistMetadata(); } catch (e) {}
            try { await this.loadCalendarEpisodesLocal(); } catch (e) {}
            
          } catch (error) {
            console.error('刷新单集元数据失败:', error);
            this.showToast('刷新失败：' + (error.response?.data?.message || error.message));
          }
        },
        
        // 刷新整个季的元数据（内容管理视图使用）
        async refreshSeasonMetadata(task) {
          try {
            if (!task || !task.match_tmdb_id) {
              console.warn('刷新季元数据失败：缺少必要参数', task);
              return;
            }
            if (task.content_type === 'movie' || (task.match && task.match.media_type === 'movie')) {
              return;
            }
            
            // 获取季数：仅使用任务匹配到的季（未匹配则不继续）
            const season_number = task.matched_latest_season_number;
            if (!season_number) {
              this.showToast('该任务未匹配季信息');
              return;
            }

            // 先刷新剧级别详情（状态/海报等），失败不阻塞季刷新
            try {
              await axios.get('/api/calendar/refresh_show', {
                params: { tmdb_id: task.match_tmdb_id }
              });
            } catch (e) {
              console.warn('刷新剧详情失败（忽略继续季刷新）:', e);
            }
            
            const response = await axios.get('/api/calendar/refresh_season', {
              params: {
                tmdb_id: task.match_tmdb_id,
                season_number: season_number
              }
            });
            
            if (response.data.success) {
              // 显示成功提示
              this.showToast(response.data.message || '季元数据刷新成功');
              
              // 刷新任务与本地剧集数据（不再触发季级刷新，避免重复日志/全量刷新）
              try {
                const tasksResponse = await axios.get('/api/calendar/tasks');
                if (tasksResponse.data && tasksResponse.data.success) {
                  this.setCalendarTasks(tasksResponse.data.data.tasks);
                  this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                  this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                  const rawTypes = tasksResponse.data.data.content_types || [];
                  this.updateContentTypes(rawTypes);
                }
              } catch (e) {}
              try { await this.loadCalendarEpisodesLocal(); } catch (e) {}
            } else {
              this.showToast(response.data.message || '季元数据刷新失败');
            }
          } catch (error) {
            console.error('刷新季元数据失败:', error);
            this.showToast('季元数据刷新失败：' + (error.response?.data?.message || error.message));
          }
        },

        // 打开编辑元数据模态框
        openEditMetadataModal(task) {
          try {
            if (!task) return;
            // 预填充表单数据
            const currentName = task.task_name || task.taskname || '';
            const taskIndex = this.getTaskIndex(task);
            const currentType = this.getContentTypeCN(task.content_type) || '';
            const currentTmdbId = (task.match && task.match.tmdb_id) || task.match_tmdb_id || (task.calendar_info && task.calendar_info.match && task.calendar_info.match.tmdb_id) || '';
            // 只用这个任务自己的季。没有季号时表单默认 1，但不能据此判断用户改过季。
            const currentSeason = task.matched_latest_season_number
              || (task.match && task.match.latest_season_number)
              || (task.calendar_info && task.calendar_info.match && task.calendar_info.match.latest_season_number)
              || '';
            const formSeason = currentSeason || 1;
            const matchedName = task.matched_show_name || '';
            const matchedYear = task.matched_year || '';

            // 构建播出时间显示字符串（包含日期偏移）
            const airTime = (task.calendar_info && task.calendar_info.local_air_time) || '';
            const airDateOffset = (task.calendar_info && task.calendar_info.air_date_offset) || 0;
            let airTimeDisplay = airTime;
            if (airTime && airDateOffset !== 0) {
              airTimeDisplay = airTime + (airDateOffset > 0 ? ` +${airDateOffset}d` : ` ${airDateOffset}d`);
            }
            
            this.editMetadata = {
              visible: true,
              original: {
                task_index: taskIndex,
                task_name: currentName,
                content_type: task.content_type || '',
                tmdb_id: currentTmdbId || '',
                season_number: formSeason,
                local_air_time: airTimeDisplay
              },
              form: {
                task_name: currentName,
                content_type: task.content_type || '',
                tmdb_id: '',
                season_number: formSeason,
                custom_poster_url: '',
                local_air_time: airTimeDisplay
              },
              display: {
                matched_label: matchedName ? `${matchedName}${matchedYear ? ' (' + matchedYear + ')' : ''}` : '未匹配',
                matched_tmdb_id: currentTmdbId || '',
                matched_season_number: currentSeason || '',
                seasonInputWidth: '32px'
              },
              hint: `若匹配结果不正确，请前往 <a href="https://www.themoviedb.org/" target="_blank" class="tmdb-link">TMDB</a> 搜索对应的正确条目，并使用该条目网址末尾的数字（即 TMDB ID）来修正匹配`
            };

            $('#editMetadataModal').modal('show');
            // 初始化季数输入宽度
            this.$nextTick(() => {
              try {
                const initVal = String(this.editMetadata.form.season_number || '1');
                const px = this.measureSeasonInputWidth(initVal);
                this.editMetadata.display['seasonInputWidth'] = px + 'px';
              } catch (e) {}
            });
          } catch (e) {
            this.showToast('打开编辑失败');
          }
        },

        // 保存编辑元数据
        async saveEditMetadata() {
          try {
            this.editMetadata.loading = true;
            // 立即刷新一次视图，确保标题处 spinner 及时渲染
            await this.$nextTick();
            // 直接强制显示并触发一次重绘，确保首帧可见
            try {
              var __sp = document.querySelector('#editMetadataModal .modal-title .spinner-border');
              if (__sp) {
                __sp.style.display = 'inline-block';
                void __sp.offsetHeight;
              }
            } catch (e) {}
            // 再让出到宏任务队列，确保浏览器先完成一次绘制
            await new Promise(function(resolve){ setTimeout(resolve, 0); });
            if (!this.editMetadata || !this.editMetadata.form) return;
            const payload = {
              task_name: this.editMetadata.original.task_name,
              new_task_name: this.editMetadata.form.task_name,
              new_content_type: this.editMetadata.form.content_type,
              new_tmdb_id: this.editMetadata.form.tmdb_id,
              custom_poster_url: this.editMetadata.form.custom_poster_url,
              local_air_time: this.editMetadata.form.local_air_time
            };
            if (this.editMetadata.original.task_index != null) {
              payload.task_index = this.editMetadata.original.task_index;
            }
            const seasonChanged = String(this.editMetadata.form.season_number ?? '') !== String(this.editMetadata.original.season_number ?? '');
            if (seasonChanged) {
              payload.new_season_number = this.editMetadata.form.season_number;
            }

            // 验证播出时间格式（如果填写了的话）
            const airTimeStr = String(payload.local_air_time || '').trim();
            if (airTimeStr) {
              // 验证格式是否为 HH:MM（24小时制，00:00 到 23:59），可选附加日期偏移：+Nd 或 -Nd（N 为天数）
              const timePattern = /^([01]?[0-9]|2[0-3]):([0-5][0-9])$/;
              const timeWithOffsetPattern = /^([01]?[0-9]|2[0-3]):([0-5][0-9])\s+([+-])(\d+)d$/;
              if (!timePattern.test(airTimeStr) && !timeWithOffsetPattern.test(airTimeStr)) {
                // 停止加载动画
                this.editMetadata.loading = false;
                // 手动隐藏 spinner，确保动画停止
                try {
                  var __sp = document.querySelector('#editMetadataModal .modal-title .spinner-border');
                  if (__sp) {
                    __sp.style.display = 'none';
                  }
                } catch (e) {}
                // 等待视图更新后再显示提示
                await this.$nextTick();
                this.showToast('播出时间格式不正确，请输入 HH:MM 格式，例如 20:00，或带日期偏移如 19:30 +1d 或 19:30 -1d');
                return;
              }
            }

            // 如果没有任何变化则直接关闭
            const noNameChange = (payload.new_task_name || '') === (this.editMetadata.original.task_name || '');
            const noTypeChange = (payload.new_content_type || '') === (this.editMetadata.original.content_type || '');
            const noRematch = !(payload.new_tmdb_id && String(payload.new_tmdb_id).trim()) && !(payload.new_season_number && String(payload.new_season_number).trim());
            const noPosterChange = !(payload.custom_poster_url && String(payload.custom_poster_url).trim());
            const noAirTimeChange = (String(payload.local_air_time || '') === String(this.editMetadata.original.local_air_time || ''));
            if (noNameChange && noTypeChange && noRematch && noPosterChange && noAirTimeChange) {
              // 重置加载状态
              this.editMetadata.loading = false;
              try {
                var __sp = document.querySelector('#editMetadataModal .modal-title .spinner-border');
                if (__sp) {
                  __sp.style.display = 'none';
                }
              } catch (e) {}
              $('#editMetadataModal').modal('hide');
              return;
            }

            const res = await axios.post('/api/calendar/edit_metadata', payload);
            if (res.data && res.data.success) {
              this.showToast(res.data.message || '保存成功');
              $('#editMetadataModal').modal('hide');
              // 热更新任务与日历
              // 避免触发"未保存修改"提示：本次更新由后端变更引发
              this.suppressConfigModifiedOnce = true;
              // 本次操作来自编辑元数据，不应提示未保存
              this.configModified = false;
              // 触发海报缓存穿透（按节目维度）：尽可能多地命中该节目的不同名称键
              try {
                const nowTick = Date.now();
                const eid = (this.editMetadata.display && this.editMetadata.display.matched_tmdb_id) || (this.editMetadata.original && this.editMetadata.original.tmdb_id);
                const taskName = (this.editMetadata.original && this.editMetadata.original.task_name) || '';
                const matchedLabel = (this.editMetadata.display && this.editMetadata.display.matched_label) || '';
                const normalizeMatchedName = (label) => {
                  try {
                    // 去掉类似 "名称 (2023)" 的年份后缀
                    const m = String(label).trim().match(/^(.*?)(\s*\(\d{4}\))?$/);
                    return (m && m[1]) ? m[1].trim() : String(label).trim();
                  } catch (e) { return String(label || '').trim(); }
                };
                const normalizedMatched = normalizeMatchedName(matchedLabel);
                // 从任务映射中找 show_name
                let showName = '';
                try {
                  if (taskName && this.calendar && this.calendar.taskMapByName && this.calendar.taskMapByName[taskName]) {
                    showName = (this.calendar.taskMapByName[taskName].show_name || '').trim();
                  }
                } catch (e) {}

                if (eid) { this.imageCacheBustById[eid] = nowTick; }
                if (taskName) { this.imageCacheBustByShowName[taskName] = nowTick; }
                if (showName) { this.imageCacheBustByShowName[showName] = nowTick; }
                if (normalizedMatched) { this.imageCacheBustByShowName[normalizedMatched] = nowTick; }
                if (!eid && !taskName && !showName && !normalizedMatched) { this.imageCacheBustTick = nowTick; }
              } catch (e) { this.imageCacheBustTick = Date.now(); }
              // 并行刷新：优先尽快更新任务列表的类型按钮与映射
              try {
                const tasksPromise = axios.get('/api/calendar/tasks');
                // 根据后端返回的信息，决定是否刷新以及刷新哪个节目
                // 只有在确实有修改（changed=true）且有有效的 tmdb_id 和 season_number 时才刷新
                let refreshPromise = Promise.resolve();
                if (res.data.changed && res.data.tmdb_id && res.data.season_number && res.data.content_type !== 'movie') {
                  // 只刷新被编辑的单个节目，使用 DEBUG 级别日志
                  const tmdbIdToRefresh = parseInt(res.data.tmdb_id);
                  const seasonNumberToRefresh = parseInt(res.data.season_number);
                  if (tmdbIdToRefresh && seasonNumberToRefresh) {
                    // 直接调用 refresh_season API，使用 DEBUG 级别日志
                    refreshPromise = axios.get('/api/calendar/refresh_season', {
                      params: {
                        tmdb_id: tmdbIdToRefresh,
                        season_number: seasonNumberToRefresh,
                        is_auto_refresh: 'false',
                        is_batch_refresh: 'false',
                        is_edit_metadata_refresh: 'true'
                      }
                    }).catch(() => {});
                  }
                }
                const tasksResponse = await tasksPromise;
                if (tasksResponse.data && tasksResponse.data.success) {
                  this.setCalendarTasks(tasksResponse.data.data.tasks);
                  try {
                    const savedSeason = parseInt(res.data && res.data.season_number, 10);
                    const savedName = (res.data && res.data.season_name) || '';
                    const savedIndex = this.getTaskIndex(this.editMetadata.original);
                    if (savedSeason) {
                      const patchSeason = (task) => {
                        if (!task) return;
                        task.matched_latest_season_number = savedSeason;
                        if (savedName) task.latest_season_name = savedName;
                        if (!task.calendar_info) task.calendar_info = {};
                        if (!task.calendar_info.match) task.calendar_info.match = {};
                        task.calendar_info.match.latest_season_number = savedSeason;
                        if (res.data && res.data.user_manual_season) {
                          task.calendar_info.user_manual_season = true;
                        }
                      };
                      if (savedIndex != null) {
                        patchSeason(this.calendar.taskMapByIndex && this.calendar.taskMapByIndex[savedIndex]);
                        const formTask = ((this.formData && this.formData.tasklist) || [])[savedIndex];
                        patchSeason(formTask);
                      }
                    }
                  } catch (e) {}
                  // 同步更新任务列表类型集合（热更新左上角类型按钮）
                  try {
                    let rawTypes = (tasksResponse.data && tasksResponse.data.data && tasksResponse.data.data.content_types) || [];
                    if (!rawTypes || rawTypes.length === 0) {
                      rawTypes = Array.from(new Set((this.calendar.tasks || []).map(t => (t && t.content_type) || '').filter(Boolean)));
                    }
                    const known = ['tv','anime','variety','documentary','movie'];
                    const uniq = Array.from(new Set(rawTypes.filter(Boolean)));
                    const ordered = uniq.sort((a,b) => {
                      const ia = known.indexOf(a); const ib = known.indexOf(b);
                      if (ia === -1 && ib === -1) return 0;
                      if (ia === -1) return 1;
                      if (ib === -1) return -1;
                      return ia - ib;
                    });
                    this.tasklist.contentTypes = ordered;
                    const validSet = ['all', ...ordered];
                    if (!validSet.includes(this.tasklist.selectedType)) {
                      this.tasklist.selectedType = 'all';
                    }
                  } catch (e) { /* 忽略类型热更新异常 */ }
                  
                  // 热更新 contentTypeByTmdbId 缓存：如果类型有变化，更新对应 tmdb_id 的缓存
                  try {
                    const originalTaskName = (this.editMetadata.original && this.editMetadata.original.task_name) || '';
                    const newTaskName = (this.editMetadata.form && this.editMetadata.form.task_name) || originalTaskName;
                    const newContentType = (this.editMetadata.form && this.editMetadata.form.content_type) || '';
                    // 如果类型有变化（!noTypeChange 为 true），更新缓存
                    if (newContentType && !noTypeChange) {
                      let tmdbId = null;
                      // 优先使用后端返回的 tmdb_id（如果有）
                      if (res.data && res.data.tmdb_id) {
                        tmdbId = res.data.tmdb_id;
                      } else {
                        // 从更新后的任务列表中找到对应的任务（使用新的任务名称）
                        const updatedTask = (this.calendar.tasks || []).find(t => {
                          const tName = (t.task_name || t.taskname || '').trim();
                          return tName === newTaskName || (originalTaskName && tName === originalTaskName);
                        });
                        if (updatedTask) {
                          // 获取任务的 tmdb_id
                          const cal = (updatedTask.calendar_info || {});
                          const match = (cal.match || {});
                          tmdbId = match.tmdb_id || cal.tmdb_id || updatedTask.match_tmdb_id;
                        }
                      }
                      if (tmdbId) {
                        // 更新缓存，确保后续筛选使用最新的类型
                        this.calendar.contentTypeByTmdbId[String(tmdbId)] = newContentType;
                      }
                    }
                  } catch (e) { /* 忽略缓存热更新异常 */ }
                }
                await refreshPromise;
                // 再次触发缓存穿透，保证刷新后的数据也使用新时间戳
                // 使用后端返回的最新 tmdb_id（如果有）
                try {
                  const nowTick = Date.now();
                  const eid = res.data.tmdb_id || (this.editMetadata.display && this.editMetadata.display.matched_tmdb_id) || (this.editMetadata.original && this.editMetadata.original.tmdb_id);
                  const taskName = (this.editMetadata.original && this.editMetadata.original.task_name) || '';
                  const matchedLabel = (this.editMetadata.display && this.editMetadata.display.matched_label) || '';
                  const normalizeMatchedName = (label) => {
                    try {
                      const m = String(label).trim().match(/^(.*?)(\s*\(\d{4}\))?$/);
                      return (m && m[1]) ? m[1].trim() : String(label).trim();
                    } catch (e) { return String(label || '').trim(); }
                  };
                  const normalizedMatched = normalizeMatchedName(matchedLabel);
                  let showName = '';
                  try {
                    if (taskName && this.calendar && this.calendar.taskMapByName && this.calendar.taskMapByName[taskName]) {
                      showName = (this.calendar.taskMapByName[taskName].show_name || '').trim();
                    }
                  } catch (e) {}

                  if (eid) { this.imageCacheBustById[eid] = nowTick; }
                  if (taskName) { this.imageCacheBustByShowName[taskName] = nowTick; }
                  if (showName) { this.imageCacheBustByShowName[showName] = nowTick; }
                  if (normalizedMatched) { this.imageCacheBustByShowName[normalizedMatched] = nowTick; }
                  if (!eid && !taskName && !showName && !normalizedMatched) { this.imageCacheBustTick = nowTick; }
                } catch (e) { this.imageCacheBustTick = Date.now(); }
                // 刷新链路结束后，确保未保存标记为false
                this.configModified = false;
              } catch (e) { /* 忽略后台刷新异常，前端不报错 */ }
            } else {
              this.showToast(res.data.message || '保存失败');
            }
          } catch (e) {
            this.showToast('保存失败：' + (e.response?.data?.message || e.message));
          } finally {
            this.editMetadata.loading = false;
          }
        },
        // 根据输入内容自适应季数输入框宽度，最小32px
        autoSizeSeasonInput(e) {
          try {
            const el = e && e.target;
            if (!el) return;
            const px = this.measureNumericInputWidth(el, el.value);
            if (this.editMetadata && this.editMetadata.display) {
              this.editMetadata.display['seasonInputWidth'] = px + 'px';
            } else {
              el.style.width = px + 'px';
            }
          } catch (err) {}
        },
        // 供初始化时测量使用
        measureSeasonInputWidth(val) {
          try {
            const el = document.querySelector('#editMetadataModal .edit-season-number');
            return this.measureNumericInputWidth(el, val);
          } catch (e) { return 32; }
        },
        
        // 格式化集数范围显示
        formatEpisodeRange(episodeNumbers, useComma = false) {
          if (!episodeNumbers || episodeNumbers.length === 0) {
            return '';
          }
          
          // 排序集数
          const sortedEpisodes = [...episodeNumbers].sort((a, b) => a - b);
          
          if (sortedEpisodes.length === 1) {
            return `第 ${sortedEpisodes[0]} 集`;
          }
          
          // 如果强制使用顿号（用于部分成功的情况）
          if (useComma) {
            return `第 ${sortedEpisodes.join('、')} 集`;
          }
          
          // 检查是否为连续集数
          const isConsecutive = sortedEpisodes.every((ep, index) => {
            if (index === 0) return true;
            return ep === sortedEpisodes[index - 1] + 1;
          });
          
          if (isConsecutive) {
            // 连续集数：第 33 至 35 集
            return `第 ${sortedEpisodes[0]} 至 ${sortedEpisodes[sortedEpisodes.length - 1]} 集`;
          } else {
            // 非连续集数：第 33、35、37 集
            return `第 ${sortedEpisodes.join('、')} 集`;
          }
        },
        
        // 计算“最近转存文件”的签名，便于快速判断是否有变化
        calcLatestFilesSignature(mapObj) {
          try {
            if (!mapObj) return '';
            const entries = Object.keys(mapObj).sort().map(k => `${k}:${mapObj[k]}`);
            return entries.join('|');
          } catch (e) { return ''; }
        },

        // 启动后台监听：每60秒轻量检查一次 task_latest_info，变更则触发热更新
        startCalendarAutoWatch() {
          try {
            if (this.calendarAutoWatchTimer) return;
            // 初始化当前签名（若任务面板已加载过最新信息可直接使用；否则置空）
            this.calendarLatestFilesSignature = this.calcLatestFilesSignature(this.taskLatestFiles);
            const tick = async () => {
              try {
                const res = await axios.get('/task_latest_info');
                if (res.data && res.data.success) {
                  const latestFiles = res.data.data.latest_files || {};
                  const sig = this.calcLatestFilesSignature(latestFiles);
                  // 如果签名发生变化，说明有文件变化
                  if (sig && sig !== this.calendarLatestFilesSignature) {
                    // 如果当前签名为空，说明是首次初始化，只更新签名，不触发刷新
                    const isFirstInit = !this.calendarLatestFilesSignature;
                    // 更新签名
                    this.calendarLatestFilesSignature = sig;
                    // 先更新任务面板数据（若有显示）
                    this.taskLatestFiles = latestFiles;
                    this.taskLatestRecords = res.data.data.latest_records || {};
                    // 同步重建"已转存"判定所需的进度映射，确保UI立即反映
                    try {
                      this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(latestFiles);
                      this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                    } catch (e) {}
                    // 转存文件变化只重读本地缓存，不触发 TMDB 刷新
                    if (!isFirstInit) {
                      try { await this.loadCalendarEpisodesLocal(); } catch (e) {}
                      try { await this.loadTodayUpdatesLocal(); } catch (e) {}
                    }
                    // 首次初始化时，只更新签名，不触发任何刷新
                  }
                }
              } catch (e) {
                // 忽略错误，下一轮继续
              }
            };
            this.calendarAutoWatchTickRef = tick;
            // 立即执行一次检查（不阻塞UI），随后每60秒执行
            setTimeout(tick, 0);
            const baseIntervalMs = this.calendar && this.calendar.manageMode ? 5 * 1000 : 60 * 1000;
            if (!document.hidden) {
              this.calendarAutoWatchTimer = setInterval(tick, baseIntervalMs);
            }
            // 页面可见性变化：隐藏时暂停，显示时恢复并立刻检查（SSE 在时不重复启轮询）
            const onFocusOrVisible = () => tick();
            const onVisibilityChange = () => {
              if (document.hidden) {
                if (this.calendarAutoWatchTimer) {
                  clearInterval(this.calendarAutoWatchTimer);
                  this.calendarAutoWatchTimer = null;
                }
              } else {
                // 页面从隐藏变为可见时，尝试重连 SSE（服务器休眠后唤醒时特别有用）
                if (!this.appSSE || !this.appSSEInitialized) {
                  try {
                    // 重置标志，允许重连
                    this.appSSEInitialized = false;
                    this.ensureGlobalSSE();
                  } catch (e) {}
                }
                // 如果 SSE 连接失败，回退到轮询
                if (!this.appSSE && !this.calendarAutoWatchTimer && this.calendarAutoWatchTickRef) {
                  const baseIntervalMs = this.calendar && this.calendar.manageMode ? 5 * 1000 : 60 * 1000;
                  this.calendarAutoWatchTimer = setInterval(this.calendarAutoWatchTickRef, baseIntervalMs);
                  this.calendarAutoWatchTickRef();
                }
              }
            };
            this.calendarAutoWatchFocusHandler = onFocusOrVisible;
            this.calendarAutoWatchVisibilityHandler = onVisibilityChange;
            window.addEventListener('focus', this.calendarAutoWatchFocusHandler);
            document.addEventListener('visibilitychange', this.calendarAutoWatchVisibilityHandler);

            // 建立/复用全局 SSE 连接（成功建立后停用轮询，失败时回退轮询）
            try {
              this.ensureGlobalSSE();
              if (this.appSSE && !this.calendarSSEListenerAdded) {
                const onChanged = async (ev) => {
                  try {
                    // 解析变更原因（后端通过 SSE data 传递）
                    let changeReason = '';
                    try { changeReason = JSON.parse(ev && ev.data || '{}').reason || ''; } catch (e) {}

                    // 如果是海报更新通知（poster_updated:<tmdb_id>），为该节目设置缓存穿透，避免使用旧缓存
                    try {
                      if (typeof changeReason === 'string' && changeReason.startsWith('poster_updated:')) {
                        const idStr = changeReason.split(':')[1] || '';
                        const eid = parseInt(idStr, 10);
                        if (!isNaN(eid)) {
                          const nowTick = Date.now();
                          this.imageCacheBustById[eid] = nowTick;
                        }
                      }
                    } catch (e) {}

                    // 先拉取最新转存信息并重建映射（用于管理视图与进度判定）
                    try {
                      const latestRes = await axios.get('/task_latest_info');
                      if (latestRes.data && latestRes.data.success) {
                        const latestFiles = latestRes.data.data.latest_files || {};
                        this.taskLatestFiles = latestFiles;
                        this.taskLatestRecords = latestRes.data.data.latest_records || {};
                        this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(latestFiles);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    
                    // 重新加载任务数据，确保内容管理页面能热更新
                    try {
                      const tasksResponse = await axios.get('/api/calendar/tasks');
                      if (tasksResponse.data.success) {
                        this.setCalendarTasks(tasksResponse.data.data.tasks);
                        this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                        // 重新构建进度映射
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                        
                        // 重新计算内容类型，确保类型按钮能热更新
                        const rawTypes = tasksResponse.data.data.content_types || [];
                        this.updateContentTypes(rawTypes);
                      }
                    } catch (e) {}
                    
                    // 若为任务编辑/保存操作，刷新任务列表 formData.tasklist，实现任务列表页面热更新
                    // 注意：task_updated 事件不重新加载任务列表，因为用户刚刚保存的数据就是最新的
                    try {
                      if (changeReason === 'edit_metadata') {
                        const dataRes = await axios.get('/data');
                        if (dataRes.data && dataRes.data.success) {
                          const cfg = dataRes.data.data || {};
                          const oldTaskCount = (this.formData.tasklist || []).length;
                          if (this.configModified) return;
                          this.replaceConfiguredTasklist(cfg.tasklist || []);
                          this.snapshotTaskShareResourceIds();
                          // 同步任务名集合用于筛选
                          this.calendar.taskNames = (this.formData.tasklist || []).map(t => t.taskname).filter(Boolean);
                          // 如任务数量变化，重建与任务相关的最新文件映射的键集合
                          if ((this.formData.tasklist || []).length !== oldTaskCount) {
                            try {
                              this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(this.taskLatestFiles || {});
                            } catch (e) {}
                          }
                        }
                      }
                    } catch (e) {}

                    // 如果是转存记录相关的通知，立即刷新今日更新数据
                    if (changeReason === 'transfer_record_created' || changeReason === 'transfer_record_updated' || changeReason === 'batch_rename_completed' || changeReason === 'crontab_task_completed') {
                        try { await this.loadTodayUpdatesLocal(); } catch (e) {}
                    }
                    
                    // 再仅本地读取并热更新日历/海报视图
                    await this.loadCalendarEpisodesLocal();
                    this.initializeCalendarDates();
                    // 并行刷新今日更新数据
                    try { await this.loadTodayUpdatesLocal(); } catch (e) {}
                  } catch (e) {}
                };
                this.onCalendarChangedHandler = onChanged;
                this.appSSE.addEventListener('calendar_changed', onChanged);
                this.calendarSSEListenerAdded = true;
                // onopen/onerror 已集中在 ensureGlobalSSE，无需重复设置
              }
            } catch (e) {
              // 忽略 SSE 失败，继续使用轮询
            }
          } catch (e) {
            // ignore
          }
        },

        // 停止后台监听并移除事件
        stopCalendarAutoWatch() {
          try {
            if (this.calendarAutoWatchTimer) {
              clearInterval(this.calendarAutoWatchTimer);
              this.calendarAutoWatchTimer = null;
            }
            if (this.calendarAutoWatchFocusHandler) {
              window.removeEventListener('focus', this.calendarAutoWatchFocusHandler);
              this.calendarAutoWatchFocusHandler = null;
            }
            if (this.calendarAutoWatchVisibilityHandler) {
              document.removeEventListener('visibilitychange', this.calendarAutoWatchVisibilityHandler);
              this.calendarAutoWatchVisibilityHandler = null;
            }
            // 不再关闭全局 SSE；仅移除本地监听（如有需要）
          } catch (e) {
            // ignore
          }
        },
        
        // 选择内容类型
        selectCalendarType(type) {
          this.calendar.selectedType = type;
          try {
            localStorage.setItem('calendar_selected_type', type);
          } catch (e) {
            // ignore
          }
          // 重新构建月视图数据以应用筛选（天内episodes依赖selectedType）
          this.initializeCalendarDates();
        },
        
        // 清除筛选器
        
        // 更新内容类型列表（用于热更新）
        updateContentTypes(rawTypes) {
          const knownOrderWithoutOther = ['movie', 'tv', 'anime', 'variety', 'documentary'];
          const hasOther = rawTypes.includes('other');
          const typeSet = new Set(rawTypes);
          const orderedKnown = knownOrderWithoutOther.filter(t => typeSet.has(t));
          const unknownTypes = rawTypes.filter(t => !knownOrderWithoutOther.concat(['other']).includes(t));
          this.calendar.contentTypes = [
            ...orderedKnown,
            ...unknownTypes,
            ...(hasOther ? ['other'] : [])
          ];
        },
        
        // 切换视图模式
        toggleCalendarViewMode() {
          this.calendar.viewMode = this.calendar.viewMode === 'poster' ? 'month' : 'poster';
          try {
            localStorage.setItem('calendar_view_mode', this.calendar.viewMode);
          } catch (e) {
            console.warn('无法持久化保存日历视图模式:', e);
          }
          this.initializeCalendarDates();
        },
        
        // 切换合并集模式
        toggleCalendarMergeEpisodes() {
          this.calendar.mergeEpisodes = !this.calendar.mergeEpisodes;
          try {
            localStorage.setItem('calendar_merge_episodes', this.calendar.mergeEpisodes.toString());
          } catch (e) {
            console.warn('无法持久化保存合并集设置:', e);
          }
          // 重新初始化日历数据以应用新的合并集设置
          this.initializeCalendarDates();
        },
        
        // 更改日期
        changeCalendarDate(action) {
          // 海报视图模式下，以选中的日期为基准进行偏移
          if (this.calendar.viewMode === 'poster') {
            // 解析选中的日期
            const selectedDateStr = this.calendar.selectedDate;
            if (!selectedDateStr) {
              // 如果没有选中日期，使用当前日期
              const currentDate = new Date(this.calendar.currentDate);
              switch (action) {
                case 'prevDay':
                  currentDate.setDate(currentDate.getDate() - 1);
                  break;
                case 'nextDay':
                  currentDate.setDate(currentDate.getDate() + 1);
                  break;
                case 'prevWeek':
                  currentDate.setDate(currentDate.getDate() - 7);
                  break;
                case 'nextWeek':
                  currentDate.setDate(currentDate.getDate() + 7);
                  break;
                case 'prevMonth':
                  currentDate.setMonth(currentDate.getMonth() - 1);
                  break;
                case 'nextMonth':
                  currentDate.setMonth(currentDate.getMonth() + 1);
                  break;
              }
              this.calendar.currentDate = currentDate;
              this.calendar.selectedDate = this.formatDateToYYYYMMDD(currentDate);
              this.initializeCalendarDates();
              return;
            }
            
            // 解析选中日期
            let selectedDate;
            try {
              const selectedDateParts = selectedDateStr.split('-');
              if (selectedDateParts.length !== 3) {
                // 日期格式不正确，回退到使用当前日期
                const currentDate = new Date(this.calendar.currentDate);
                switch (action) {
                  case 'prevDay': currentDate.setDate(currentDate.getDate() - 1); break;
                  case 'nextDay': currentDate.setDate(currentDate.getDate() + 1); break;
                  case 'prevWeek': currentDate.setDate(currentDate.getDate() - 7); break;
                  case 'nextWeek': currentDate.setDate(currentDate.getDate() + 7); break;
                  case 'prevMonth': currentDate.setMonth(currentDate.getMonth() - 1); break;
                  case 'nextMonth': currentDate.setMonth(currentDate.getMonth() + 1); break;
                }
                this.calendar.currentDate = currentDate;
                this.calendar.selectedDate = this.formatDateToYYYYMMDD(currentDate);
                this.initializeCalendarDates();
                return;
              }
              selectedDate = new Date(
                parseInt(selectedDateParts[0], 10),
                parseInt(selectedDateParts[1], 10) - 1,
                parseInt(selectedDateParts[2], 10)
              );
              // 验证日期是否有效
              if (isNaN(selectedDate.getTime())) {
                throw new Error('Invalid date');
              }
            } catch (e) {
              // 日期解析失败，回退到使用当前日期
              const currentDate = new Date(this.calendar.currentDate);
              switch (action) {
                case 'prevDay': currentDate.setDate(currentDate.getDate() - 1); break;
                case 'nextDay': currentDate.setDate(currentDate.getDate() + 1); break;
                case 'prevWeek': currentDate.setDate(currentDate.getDate() - 7); break;
                case 'nextWeek': currentDate.setDate(currentDate.getDate() + 7); break;
                case 'prevMonth': currentDate.setMonth(currentDate.getMonth() - 1); break;
                case 'nextMonth': currentDate.setMonth(currentDate.getMonth() + 1); break;
              }
              this.calendar.currentDate = currentDate;
              this.calendar.selectedDate = this.formatDateToYYYYMMDD(currentDate);
              this.initializeCalendarDates();
              return;
            }
            
            // 计算新日期
            const newDate = new Date(selectedDate);
            switch (action) {
              case 'prevDay':
                newDate.setDate(newDate.getDate() - 1);
                break;
              case 'nextDay':
                newDate.setDate(newDate.getDate() + 1);
                break;
              case 'prevWeek':
                newDate.setDate(newDate.getDate() - 7);
                break;
              case 'nextWeek':
                newDate.setDate(newDate.getDate() + 7);
                break;
              case 'prevMonth':
                newDate.setMonth(newDate.getMonth() - 1);
                break;
              case 'nextMonth':
                newDate.setMonth(newDate.getMonth() + 1);
                break;
            }
            
            const newDateStr = this.formatDateToYYYYMMDD(newDate);
            
            // 检查新日期是否在当前视图范围内
            const currentViewStart = new Date(this.calendar.currentDate);
            const availableWidth = this.getCalendarAvailableWidth();
            const minColumnWidth = 140;
            const columnGap = 20;
            const eps = 0.1;
            const maxColumns = Math.max(2, Math.floor((availableWidth + columnGap - eps) / (minColumnWidth + columnGap)));
            const currentViewEnd = new Date(currentViewStart);
            currentViewEnd.setDate(currentViewStart.getDate() + maxColumns - 1);
            
            // 比较日期（只比较年月日，忽略时间）
            const newDateOnly = new Date(newDate.getFullYear(), newDate.getMonth(), newDate.getDate());
            const viewStartOnly = new Date(currentViewStart.getFullYear(), currentViewStart.getMonth(), currentViewStart.getDate());
            const viewEndOnly = new Date(currentViewEnd.getFullYear(), currentViewEnd.getMonth(), currentViewEnd.getDate());
            
            // 如果新日期在视图范围内，只更新选中日期，不改变视图
            if (newDateOnly >= viewStartOnly && newDateOnly <= viewEndOnly) {
              this.calendar.selectedDate = newDateStr;
            } else {
              // 如果新日期不在视图范围内，调整视图使新日期在范围内
              // 将新日期设置为视图的起始日期
              this.calendar.currentDate = newDate;
              this.calendar.selectedDate = newDateStr;
              this.initializeCalendarDates();
            }
          } else {
            // 日历视图模式
            if (action === 'prevDay' || action === 'nextDay') {
              // 前后一天切换：基于选中的日期进行切换
              const selectedDateStr = this.calendar.selectedDate;
              if (!selectedDateStr) {
                // 如果没有选中日期，使用当前日期
                const currentDate = new Date(this.calendar.currentDate);
                if (action === 'prevDay') {
                  currentDate.setDate(currentDate.getDate() - 1);
                } else {
                  currentDate.setDate(currentDate.getDate() + 1);
                }
                this.calendar.currentDate = currentDate;
                this.calendar.selectedDate = this.formatDateToYYYYMMDD(currentDate);
                this.initializeCalendarDates();
                return;
              }
              
              // 解析选中日期
              let selectedDate;
              try {
                const selectedDateParts = selectedDateStr.split('-');
                if (selectedDateParts.length !== 3) {
                  throw new Error('Invalid date format');
                }
                selectedDate = new Date(
                  parseInt(selectedDateParts[0], 10),
                  parseInt(selectedDateParts[1], 10) - 1,
                  parseInt(selectedDateParts[2], 10)
                );
                if (isNaN(selectedDate.getTime())) {
                  throw new Error('Invalid date');
                }
              } catch (e) {
                // 日期解析失败，回退到使用当前日期
                const currentDate = new Date(this.calendar.currentDate);
                if (action === 'prevDay') {
                  currentDate.setDate(currentDate.getDate() - 1);
                } else {
                  currentDate.setDate(currentDate.getDate() + 1);
                }
                this.calendar.currentDate = currentDate;
                this.calendar.selectedDate = this.formatDateToYYYYMMDD(currentDate);
                this.initializeCalendarDates();
                return;
              }
              
              // 计算新日期
              const newDate = new Date(selectedDate);
              if (action === 'prevDay') {
                newDate.setDate(newDate.getDate() - 1);
              } else {
                newDate.setDate(newDate.getDate() + 1);
              }
              
              const newDateStr = this.formatDateToYYYYMMDD(newDate);
              
              // 检查新日期是否在当前月份
              const currentMonth = this.calendar.currentDate.getMonth();
              const currentYear = this.calendar.currentDate.getFullYear();
              const newMonth = newDate.getMonth();
              const newYear = newDate.getFullYear();
              
              // 如果新日期是当月，只更新选中日期
              if (newYear === currentYear && newMonth === currentMonth) {
                this.calendar.selectedDate = newDateStr;
              } else {
                // 如果新日期跨月了，切换到对应月份的日期范围和视图
                this.calendar.currentDate = newDate;
                this.calendar.selectedDate = newDateStr;
                this.initializeCalendarDates();
              }
            } else {
              // 其他操作（前后一月、前后一周等）保持原有逻辑
              const currentDate = new Date(this.calendar.currentDate);
              
              switch (action) {
                case 'prevWeek':
                  currentDate.setDate(currentDate.getDate() - 7);
                  break;
                case 'nextWeek':
                  currentDate.setDate(currentDate.getDate() + 7);
                  break;
                case 'prevMonth':
                  currentDate.setMonth(currentDate.getMonth() - 1);
                  break;
                case 'nextMonth':
                  currentDate.setMonth(currentDate.getMonth() + 1);
                  break;
              }
              
              this.calendar.currentDate = currentDate;
              // 切换月份后，如果当前没有选中日期或选中日期不在新月份，则选中新月份的第一天
              const newMonth = currentDate.getMonth();
              const newYear = currentDate.getFullYear();
              const selectedDateStr = this.calendar.selectedDate;
              let needUpdateSelected = true;
              
              if (selectedDateStr) {
                try {
                  const selectedDateParts = selectedDateStr.split('-');
                  if (selectedDateParts.length === 3) {
                    const selectedDate = new Date(
                      parseInt(selectedDateParts[0], 10),
                      parseInt(selectedDateParts[1], 10) - 1,
                      parseInt(selectedDateParts[2], 10)
                    );
                    if (!isNaN(selectedDate.getTime()) && 
                        selectedDate.getFullYear() === newYear && 
                        selectedDate.getMonth() === newMonth) {
                      // 选中日期在新月份内，保持不变
                      needUpdateSelected = false;
                    }
                  }
                } catch (e) {
                  // 解析失败，需要更新
                }
              }
              
              if (needUpdateSelected) {
                // 选中新月份的第一天
                const firstDay = new Date(newYear, newMonth, 1);
                this.calendar.selectedDate = this.formatDateToYYYYMMDD(firstDay);
              }
              
              this.initializeCalendarDates();
            }
          }
        },
        
        // 回到今天
        goToToday() {
          const today = new Date();
          this.calendar.currentDate = today;
          // 更新selectedDate为今天的日期
          this.calendar.selectedDate = this.formatDateToYYYYMMDD(today);
          this.initializeCalendarDates();
        },
        
        // 处理海报悬停
        handleCalendarPosterHover(event, episode) {
          // 从图片提取颜色并为覆盖层生成渐变背景（与影视发现页一致）
          const posterElement = event.currentTarget;
          const imgElement = posterElement.querySelector('img');
          const overlayElement = posterElement.querySelector('.calendar-poster-overlay');
          const overviewElement = overlayElement ? overlayElement.querySelector('.info-line.overview') : null;

          if (imgElement && overlayElement) {
            if (imgElement.complete) {
              const gradient = this.createGradientFromImage(imgElement);
              overlayElement.style.background = gradient;
            } else {
              overlayElement.style.background = 'rgba(10, 8, 30, 0.88)';
            }
          }

          // 按行数截断：根据宽度估算每行字符数与行高，保证最后一行完整并追加省略号
          if (overviewElement) {
            try {
              const maxHeightRatio = 0.6; // 简介最高占比60%
              const posterHeight = posterElement.clientHeight || 0;
              const overlayStyles = window.getComputedStyle(overviewElement);
              const lineHeight = parseFloat(overlayStyles.lineHeight) || 18; // 兜底18px
              const fontSize = parseFloat(overlayStyles.fontSize) || 14; // 兜底14px
              const containerWidth = posterElement.clientWidth || 0;
              if (!posterHeight || !containerWidth || !lineHeight) return;

              const maxHeight = Math.floor(posterHeight * maxHeightRatio);
              const maxLines = Math.max(1, Math.floor(maxHeight / lineHeight));

              // 基于经验的单行字符估算（中文字符大约 ~0.55 * 宽度/字体大小）
              const charsPerLine = Math.max(6, Math.floor(containerWidth / (fontSize * 0.55)));

              const fullText = overviewElement.getAttribute('data-fulltext') || overviewElement.textContent || '';
              // 如果天然高度未超过限制则不处理
              overviewElement.textContent = fullText;
              overviewElement.style.maxHeight = '';
              const naturalHeight = overviewElement.scrollHeight;
              if (naturalHeight <= maxHeight) {
                return; // 文本本来就不超出，无需截断
              }

              // 目标字符上限（留出省略号空间）
              const targetChars = Math.max(1, (maxLines * charsPerLine) - 1);

              // 二分查找截断位置，确保不超过最大高度
              let left = 0, right = fullText.length, best = 0;
              while (left <= right) {
                const mid = Math.floor((left + right) / 2);
                const trial = fullText.slice(0, Math.min(mid, targetChars)) + '…';
                overviewElement.textContent = trial;
                if (overviewElement.scrollHeight <= maxHeight) {
                  best = mid;
                  left = mid + 1;
                } else {
                  right = mid - 1;
                }
              }

              const finalText = fullText.length > best ? (fullText.slice(0, Math.min(best, targetChars)) + '…') : fullText;
              overviewElement.textContent = finalText;
            } catch (e) {
              // ignore
            }
          }
        },
        
        // 隐藏海报悬停
        hideCalendarPosterHover() {
          // 仅由CSS控制透明度，不重置背景以保留取色渐变
        },
        
        // 获取剧集海报URL
        getEpisodePosterUrl(episode) {
          // 优先使用本地缓存海报
          if (episode.poster_local_path) {
            // 确保路径以 / 开头，避免相对路径问题
            const path = episode.poster_local_path.startsWith('/') 
              ? episode.poster_local_path 
              : '/' + episode.poster_local_path;
            // 优先使用按节目维度的缓存穿透参数
            let tick = 0;
            try {
              const eid = (episode.tmdb_id || episode.tv_id || episode.id);
              const sname = (episode.show_name || '').trim();
              if (eid && this.imageCacheBustById && this.imageCacheBustById[eid]) {
                tick = this.imageCacheBustById[eid];
              } else if (sname && this.imageCacheBustByShowName && this.imageCacheBustByShowName[sname]) {
                tick = this.imageCacheBustByShowName[sname];
              } else {
                // 优化：任务列表海报视图下，未命中特定节目/名称的情况下不使用全局穿透参数，避免本地海报反复绕过浏览器缓存
                // 仅对日历等视图保留全局 bust（以确保热更新及时生效）
                if (this.activeTab === 'calendar') {
                  tick = this.imageCacheBustTick || 0;
                } else {
                  tick = 0;
                }
              }
            } catch (e) { tick = this.imageCacheBustTick || 0; }
            return tick ? `${path}?t=${tick}` : path;
          }
          
          // 如果没有海报，返回默认图片
          return '/static/images/no-poster.svg';
        },
        
        // 处理图片加载错误
        handleCalendarImageError(event) {
          console.warn('海报加载失败:', event.target.src);
          event.target.src = '/static/images/no-poster.svg';
        },
        
        // ===== 精简版“已转存”判定：仅依据任务列表最近转存文件构建的映射 =====
        // 提取进度（优先按任务名命中，其次按剧名命中）
        getSimpleProgress(episode) {
          if (!episode) return null;
          // 1) 任务名映射
          const tname = episode.task_info && episode.task_info.task_name ? episode.task_info.task_name : null;
          if (tname && this.calendar.progressByTaskName && this.calendar.progressByTaskName[tname]) {
            const p = this.calendar.progressByTaskName[tname] || {};
            const epNum = p.episode_number != null ? parseInt(p.episode_number) : null;
            const air = p.air_date || null;
            return { episode_number: isNaN(epNum) ? null : epNum, air_date: air };
          }
          // 2) 剧名映射
          const sname = episode.show_name || null;
          if (sname && this.calendar.progressByShowName && this.calendar.progressByShowName[sname]) {
            const p = this.calendar.progressByShowName[sname] || {};
            const epNum = p.episode_number != null ? parseInt(p.episode_number) : null;
            const air = p.air_date || null;
            return { episode_number: isNaN(epNum) ? null : epNum, air_date: air };
          }
          return null;
        },

        // 用于比较的集号（合并集取末尾一集；否则取自身集号）
        getEpisodeCompareNumber(episode) {
          if (!episode) return null;
          if (episode.is_merged && episode.episode_range && episode.episode_range.end != null) {
            const n = parseInt(episode.episode_range.end);
            return isNaN(n) ? null : n;
          }
          if (episode.episode_number != null) {
            const n = parseInt(episode.episode_number);
            return isNaN(n) ? null : n;
          }
          return null;
        },

        // 统一判断“是否已转存/已完成”
        isEpisodeReachedProgress(episode) {
          const prog = this.getSimpleProgress(episode);
          if (!prog) return false;
          const lastNum = this.getEpisodeCompareNumber(episode);
          if (prog.episode_number != null && lastNum != null) {
            return lastNum <= prog.episode_number;
          }
          if (prog.air_date && episode && episode.air_date) {
            return episode.air_date <= prog.air_date;
          }
          return false;
        },

        // 判断剧集是否“已播出”（用于前端样式展示）
        // 说明：
        // - 优先使用 display_air_date（已按配置时区处理），否则回退到 air_date
        // - 若后端提供 is_aired，则以该布尔值为准，保证前后端一致
        // - 否则仅按日期与本地“今天”比较：日期早于或等于今天视为已播出（兼容旧版本）
        // - 合并集场景下，使用合并集自身日期（同一天的多集会同时视为已播出或未播出，仅在缺少 is_aired 时生效）
        isEpisodeAiredForDisplay(episode) {
          try {
            if (!episode) return false;
            // 优先使用后端返回的 is_aired，保证与后端统计逻辑一致
            if (Object.prototype.hasOwnProperty.call(episode, 'is_aired')) {
              return !!episode.is_aired;
            }
            const dateStr = String(episode.display_air_date || episode.air_date || '').trim();
            if (!dateStr) return false;
            const todayStr = this.formatDateToYYYYMMDD(new Date());
            return dateStr <= todayStr;
          } catch (e) {
            return false;
          }
        },

        
        
        // 读取日历条目的媒体类型。电影的日历数据使用虚拟 S01E01，
        // 因此必须优先依据明确的媒体类型判断是否显示季集编号。
        getEpisodeMediaType(episode) {
          try {
            if (!episode || typeof episode !== 'object') return '';
            const taskInfo = episode.task_info && typeof episode.task_info === 'object'
              ? episode.task_info
              : {};
            const taskMatch = taskInfo.match && typeof taskInfo.match === 'object'
              ? taskInfo.match
              : {};
            const match = episode.match && typeof episode.match === 'object'
              ? episode.match
              : {};
            const values = [
              episode.media_type,
              episode.content_type,
              match.media_type,
              match.content_type,
              taskInfo.media_type,
              taskInfo.content_type,
              taskMatch.media_type,
              taskMatch.content_type,
              episode.type,
              episode.ep_type,
              episode.episode_type
            ];
            const normalized = values
              .map(value => value == null ? '' : String(value).trim().toLowerCase())
              .filter(Boolean);

            // 任一明确字段标记为 movie 即按电影处理。这样可以兼容旧任务中
            // content_type 仍为 other、但单集 type 已保存为 movie 的数据。
            if (normalized.includes('movie')) return 'movie';
            return normalized.find(value => ['tv', 'anime', 'variety', 'documentary', 'other'].includes(value)) || '';
          } catch (e) {
            return '';
          }
        },

        isMovieEpisode(episode) {
          return this.getEpisodeMediaType(episode) === 'movie';
        },

        // 获取条目的标题。电影优先使用影片/单集名称，电视剧在缺少节目名时
        // 才回退到单集名称，避免把普通剧集的单集标题当成节目标题。
        getEpisodeTitle(episode) {
          try {
            if (!episode || typeof episode !== 'object') return '';
            const value = this.isMovieEpisode(episode)
              ? (episode.name || episode.title || episode.show_name)
              : (episode.show_name || episode.title || episode.name);
            return String(value == null ? '' : value).trim();
          } catch (e) {
            return '';
          }
        },

        // 获取节目名称（供卡片和月历标题使用）。
        getEpisodeShowName(episode) {
          return this.getEpisodeTitle(episode);
        },

        // 将季集字段转换成可用于格式化的整数。0 是合法的特别篇季/集号，
        // 只有缺失或无法解析时才视为没有编号。
        getEpisodeNumberValue(value) {
          if (value === null || value === undefined || String(value).trim() === '') return null;
          const number = Number(value);
          return Number.isFinite(number) ? Math.trunc(number) : null;
        },

        // 获取剧集显示集数。电影使用虚拟的 S01E01，仅展示影片名称，不显示该编号；
        // 历史数据没有媒体类型时，只有季号和集号都存在才生成 SxxExx。
        getEpisodeDisplayNumber(episode) {
          if (!episode || this.isMovieEpisode(episode)) return '';
          if (episode.is_merged) {
            const hasMergedNumbers = (
              this.getEpisodeNumberValue(episode.season_number) !== null
              && (
                this.getEpisodeNumberValue(episode.episode_range && episode.episode_range.end) !== null
                || (Array.isArray(episode.original_episodes) && episode.original_episodes.some(item => (
                  this.getEpisodeNumberValue(item && item.season_number) !== null
                  && this.getEpisodeNumberValue(item && item.episode_number) !== null
                )))
              )
            );
            if (!hasMergedNumbers) return '';
            // 合并集直接使用格式化后的集数
            return episode.episode_number == null ? '' : String(episode.episode_number);
          }
          const season = this.getEpisodeNumberValue(episode.season_number);
          const episodeNumber = this.getEpisodeNumberValue(episode.episode_number);
          if (season === null || episodeNumber === null) return '';
          return `S${String(season).padStart(2, '0')}E${String(episodeNumber).padStart(2, '0')}`;
        },

        // 获取仅集数格式（省略季）
        getEpisodeOnlyNumber(episode) {
          if (!episode || this.isMovieEpisode(episode)) return '';
          if (episode.is_merged) {
            if (!this.getEpisodeDisplayNumber(episode)) return '';
            // 合并集：S01E34-E38 -> E34-E38
            return episode.episode_number == null ? '' : String(episode.episode_number).replace(/^S\d+/, '');
          }
          const episodeNumber = this.getEpisodeNumberValue(episode.episode_number);
          return episodeNumber === null ? '' : `E${String(episodeNumber).padStart(2, '0')}`;
        },

        // 获取纯数字格式
        getNumberOnly(episode) {
          if (!episode || this.isMovieEpisode(episode)) return '';
          if (episode.is_merged) {
            if (!this.getEpisodeDisplayNumber(episode)) return '';
            // 合并集：S01E34-E38 -> 34-38
            return episode.episode_number == null
              ? ''
              : String(episode.episode_number).replace(/^S\d+E/, '').replace(/E/g, '');
          }
          const episodeNumber = this.getEpisodeNumberValue(episode.episode_number);
          return episodeNumber === null ? '' : String(episodeNumber).padStart(2, '0');
        },

        // 获取日历条目的完整显示标题。保留电视剧现有的“剧名 SxxExx”格式，
        // 电影和缺少季集编号的历史条目只返回标题本身。
        getEpisodeDisplayTitle(episode) {
          const title = this.getEpisodeTitle(episode);
          if (!title) return '';
          const displayNumber = this.getEpisodeDisplayNumber(episode);
          return displayNumber ? `${title} ${displayNumber}` : title;
        },

        // 获取剧集提示信息
        getEpisodeTooltip(episode) {
          // 规范：集数悬停显示对应集在 TMDB 上的单集标题
          // 普通：SxxExx 标题
          // 合并：逐行列出每一集：SxxExx 标题
          // 电影和缺少编号的历史条目只显示标题，不虚构 S01E01。
          // 扩展：若存在节目级播出时间（local_air_time），则在前面追加时间，例如：
          //       18:00 S01E17 标题
          //       18:00 S01E18 标题
          const title = this.getEpisodeTitle(episode);
          if (this.isMovieEpisode(episode)) return title;
          const getEpisodeName = item => {
            try {
              if (!item || typeof item !== 'object') return '';
              return String(item.name || item.title || item.show_name || '').trim();
            } catch (e) {
              return '';
            }
          };
          const tooltipTitle = getEpisodeName(episode);

          const pad2 = n => String(n).padStart(2, '0');
          // 仅使用节目级播出时间（local_air_time），不使用全局刷新时间；
          // 未配置 local_air_time 时保持原有行为（不显示时间）
          let timePrefix = '';
          try {
            const raw = (episode && episode.local_air_time) ? String(episode.local_air_time).trim() : '';
            if (raw) {
              // 只取 HH:MM 部分，忽略可选的日期偏移（例如 "+1d"）
              const m = raw.match(/^([0-2]?\d:[0-5]\d)/);
              const hhmm = m ? m[1] : raw;
              timePrefix = hhmm ? (hhmm + ' ') : '';
            }
          } catch (e) {
            timePrefix = '';
          }

          const formatEpisodeLine = (item, fallbackSeason) => {
            const season = this.getEpisodeNumberValue(item && item.season_number);
            const episodeNumber = this.getEpisodeNumberValue(item && item.episode_number);
            const effectiveSeason = season === null ? fallbackSeason : season;
            if (effectiveSeason === null || episodeNumber === null) {
              return { text: getEpisodeName(item) || tooltipTitle, numbered: false };
            }
            const itemTitle = getEpisodeName(item);
            const prefix = `S${pad2(effectiveSeason)}E${pad2(episodeNumber)}`;
            return { text: `${prefix}${itemTitle ? ` ${itemTitle}` : ''}`, numbered: true };
          };

          if (episode && episode.is_merged && Array.isArray(episode.original_episodes) && episode.original_episodes.length) {
            const fallbackSeason = this.getEpisodeNumberValue(episode.season_number);
            const lines = episode.original_episodes
              .map(ep => formatEpisodeLine(ep, fallbackSeason))
              .filter(line => line && line.text)
              .map(line => `${line.numbered ? timePrefix : ''}${line.text}`.trim());
            return lines.length ? lines.join('\n') : tooltipTitle;
          }

          const line = formatEpisodeLine(episode, null);
          return line.numbered ? `${timePrefix}${line.text}`.trim() : line.text;
        },

        // 打开剧的TMDB页面
        openShowTmdbPage(episode) {
          try {
            const tmdbId = episode.tmdb_id || (episode.task_info && episode.task_info.match && episode.task_info.match.tmdb_id) || (episode.task_info && episode.task_info.tmdb_id);
            if (tmdbId) {
              const mediaType = this.isMovieEpisode(episode) ? 'movie' : 'tv';
              const url = `https://www.themoviedb.org/${mediaType}/${tmdbId}`;
              window.open(url, '_blank');
            }
          } catch (e) {
            console.warn('打开剧TMDB页面失败', e);
          }
        },

        // 打开"内容管理"任务匹配到的节目的 TMDB 页面
        openTaskMatchedTmdbPage(task) {
          try {
            if (!task) return;
            const tmdbId = (task.match && task.match.tmdb_id) || task.match_tmdb_id || (task.calendar_info && task.calendar_info.match && task.calendar_info.match.tmdb_id) || task.tmdb_id;
            if (tmdbId) {
              const match = (task.match || (task.calendar_info && task.calendar_info.match) || {});
              const mediaType = match.media_type === 'movie' || task.content_type === 'movie' ? 'movie' : 'tv';
              const url = `https://www.themoviedb.org/${mediaType}/${tmdbId}`;
              window.open(url, '_blank');
            }
          } catch (e) {
            console.warn('打开任务匹配TMDB页面失败', e);
          }
        },
        openEditMetadataSeasonPage() {
          const display = this.editMetadata && this.editMetadata.display;
          const tmdbId = display && display.matched_tmdb_id;
          const season = display && display.matched_season_number;
          if (!tmdbId || season == null || season === '') return;
          window.open(`https://www.themoviedb.org/tv/${tmdbId}/season/${parseInt(season, 10)}`, '_blank');
        },
        // 获取任务的 TMDB ID（用于任务列表海报视图）
        getTaskTmdbId(task) {
          try {
            if (!task) return null;
            // 优先从 calendar.tasks 中获取匹配的任务信息
            const calendarTask = this.getCalendarTaskForTask(task);
            if (calendarTask) {
              return (calendarTask.match && calendarTask.match.tmdb_id) || calendarTask.match_tmdb_id || calendarTask.tmdb_id;
            }
            // 如果 calendar.tasks 中没有，则从任务配置中获取
            const cal = (task.calendar_info) || {};
            const match = cal.match || {};
            return match.tmdb_id || task.tmdb_id;
          } catch (e) {
            return null;
          }
        },
        getTaskMediaType(task) {
          try {
            if (!task) return 'tv';
            const calendarTask = this.getCalendarTaskForTask(task);
            const source = calendarTask || task;
            const cal = source.calendar_info || {};
            const match = source.match || cal.match || {};
            return match.media_type === 'movie' || source.content_type === 'movie' ? 'movie' : 'tv';
          } catch (e) {
            return 'tv';
          }
        },
        // 获取任务的季数（用于任务列表海报视图）
        getTaskSeasonNumber(task) {
          try {
            if (!task) return null;
            // 优先从 calendar.tasks 中获取匹配的任务信息
            const calendarTask = this.getCalendarTaskForTask(task);
            if (calendarTask) {
              return (calendarTask.match && calendarTask.match.latest_season_number) || 
                     calendarTask.matched_latest_season_number || 
                     calendarTask.season_number;
            }
            // 如果 calendar.tasks 中没有，则从任务配置中获取
            const cal = (task.calendar_info) || {};
            const match = cal.match || {};
            return match.latest_season_number || task.season_number;
          } catch (e) {
            return null;
          }
        },
        // 打开任务列表海报视图中任务的 TMDB 页面
        openTaskTmdbPage(task) {
          try {
            if (!task) return;
            const tmdbId = this.getTaskTmdbId(task);
            if (tmdbId) {
              const mediaType = this.getTaskMediaType(task);
              if (mediaType === 'movie') {
                window.open(`https://www.themoviedb.org/movie/${tmdbId}`, '_blank');
                return;
              }
              // 获取匹配的季数
              const seasonNumber = this.getTaskSeasonNumber(task);
              if (seasonNumber) {
                // 打开特定季的页面
                const url = `https://www.themoviedb.org/tv/${tmdbId}/season/${seasonNumber}`;
                window.open(url, '_blank');
              } else {
                // 如果没有季数信息，则打开整个节目的页面
                const url = `https://www.themoviedb.org/tv/${tmdbId}`;
                window.open(url, '_blank');
              }
            }
          } catch (e) {
            console.warn('打开任务TMDB页面失败', e);
          }
        },

        // 打开集的TMDB页面（合并集打开最后一集）
        openEpisodeTmdbPage(episode) {
          try {
            const tmdbId = episode.tmdb_id || (episode.task_info && episode.task_info.match && episode.task_info.match.tmdb_id) || (episode.task_info && episode.task_info.tmdb_id);
            if (!tmdbId) return;
            const season = episode.season_number || (episode.original_episodes && episode.original_episodes.length ? episode.original_episodes[0].season_number : 1);
            const episodeNum = episode.is_merged && episode.episode_range ? episode.episode_range.end : episode.episode_number;
            if (!season || !episodeNum) return;
            const url = `https://www.themoviedb.org/tv/${tmdbId}/season/${parseInt(season)}/episode/${parseInt(episodeNum)}`;
            window.open(url, '_blank');
          } catch (e) {
            console.warn('打开集TMDB页面失败', e);
          }
        },

        // 获取插件配置的占位符文本
        getPluginConfigPlaceholder(pluginName, key) {
          const placeholders = {
            aria2: {
              host_port: "Aria2 RPC 地址，如：192.168.1.100:6800",
              secret: "Aria2 RPC 密钥",
              dir: "下载目录，需要 Aria2 拥有读写权限，如：/downloads"
            },
            alist: {
              url: "AList 服务器地址，如：http://192.168.1.100:5244",
              token: "AList 访问令牌，在 AList 的管理 - 设置 - 其他中获取", 
              storage_id: "AList 服务器夸克存储的 ID，多个 ID 用逗号分隔，如：1, 2, 3"
            },
            alist_strm: {
              url: "AList Strm 服务器地址，如：http://192.168.1.100:5000",
              cookie: "AList Strm 的 Cookie，通过 F12 抓取，关键参数：session=ey***",
              config_id: "要触发运行的配置 ID，多个 ID 用逗号分隔，如：1, 2, 3"
            },
            alist_strm_gen: {
              url: "AList 服务器地址，如：http://192.168.1.100:5244",
              token: "AList 访问令牌，在 AList 的管理 - 设置 - 其他中获取",
              storage_id: "AList 服务器夸克存储的 ID",
              strm_save_dir: "生成的 strm 文件的保存路径，如：/volume1/media/strm，请确保宿主机路径和容器路径映射一致",
              strm_replace_host: "strm 文件内链接的主机地址，可选，缺省时使用 url"
            },
            plex: {
              url: "Plex 服务器地址，如：http://192.168.1.100:32400",
              token: "Plex 访问令牌，通过 F12 抓取（或通过 XML 地址获取）",
              quark_root_path: "夸克根目录在 Plex 中的路径，多个路径用逗号分隔，如：/volume1/media/quark1, /volume1/media/quark2"
            },
            emby: {
              url: "Emby 服务器地址，如：http://192.168.1.100:8096",
              token: "Emby 的 API 密钥，在 Emby 的管理 - 高级 - API 密钥中生成"
            },
            feiniu: {
              url: "飞牛影视服务器地址，如：http://192.168.1.100:5666",
              username: "fnOS 账号用户名",
              password: "fnOS 账号密码"
            }
          };
          
          return placeholders[pluginName]?.[key] || '';
        },

        // 获取插件配置的帮助文本
        getPluginConfigHelp(pluginName, key) {
          const helpTexts = {
            aria2: {
              host_port: "Aria2 RPC服务地址，确保网络可达且端口开放",
              secret: "Aria2 RPC密钥，用于安全认证",
              dir: "下载文件的保存目录，确保Aria2有读写权限"
            },
            alist: {
              url: "AList服务器地址，用于获取存储信息",
              token: "AList访问令牌，用于API调用",
              storage_id: "多账号支持：多个存储ID用逗号分隔，顺序与Cookie顺序对应，如：1, 2, 3"
            },
            alist_strm: {
              url: "AList Strm服务器地址",
              cookie: "AList Strm的Cookie",
              config_id: "要触发运行的配置ID，多个ID用逗号分隔，如：1, 2, 3"
            },
            alist_strm_gen: {
              url: "AList服务器地址，用于获取存储信息",
              token: "AList访问令牌，用于API调用",
              storage_id: "夸克网盘在AList中的存储ID，在AList的存储管理中查看",
              strm_save_dir: "生成的strm文件的保存路径，确保有写入权限",
              strm_replace_host: "strm文件内链接的主机地址，用于替换默认的AList地址"
            },
            plex: {
              url: "Plex服务器地址",
              token: "Plex访问令牌",
              quark_root_path: "夸克根目录在Plex中的路径，多个路径用逗号分隔，如：/volume1/media/quark1, /volume1/media/quark2"
            },
            emby: {
              url: "Emby服务器地址",
              token: "Emby的API密钥"
            },
            feiniu: {
              url: "飞牛影视使用 fnOS 私有接口，填 NAS 局域网地址和系统账号",
              username: "需要有媒体库访问权限的账号",
              password: "需要有媒体库访问权限的账号"
            }
          };
          
          return helpTexts[pluginName]?.[key] || '';
        },

        // 获取插件任务配置
        getPluginTaskConfig(pluginName) {
          const taskConfigs = {
            aria2: {
              auto_download: true,
              pause: false,
              auto_delete_quark_files: false
            },
            alist_strm_gen: {
              auto_gen: true
            },
            emby: {
              try_match: true,
              media_id: ""
            },
            alist: {
              auto_refresh: true
            },
            alist_strm: {
              auto_run: true
            },
            plex: {
              auto_refresh: true
            },
            smartstrm: {
              auto_run: true
            }
          };
          return taskConfigs[pluginName] || {};
        },

        // 获取插件配置模式的帮助文本
        getPluginConfigModeHelp(pluginName) {
          return "选择插件的配置模式：独立配置允许每个任务单独设置，全局配置则所有任务共享同一套设置，且只能在系统配置页面修改";
        },

        // 获取插件任务配置的帮助文本
        getPluginTaskConfigHelp(pluginName, key) {
          const helpTexts = {
            aria2: {
              auto_download: "是否自动添加下载任务",
              pause: "添加任务后为暂停状态，不自动开始（手动下载）",
              auto_delete_quark_files: "是否在添加下载任务后自动删除夸克网盘文件"
            },
            alist_strm_gen: {
              auto_gen: "是否自动生成strm文件"
            },
            emby: {
              try_match: "是否尝试自动匹配媒体",
              media_id: "指定要刷新的媒体ID，留空则自动匹配，0表示不刷新"
            },
            alist: {
              auto_refresh: "是否自动刷新 AList 目录"
            },
            alist_strm: {
              auto_run: "是否自动触发 alist-strm 配置运行"
            },
            plex: {
              auto_refresh: "是否自动刷新 Plex 媒体库"
            },
            smartstrm: {
              auto_run: "是否自动触发 SmartStrm 任务"
            }
          };
          return helpTexts[pluginName]?.[key] || '';
        },

        // 获取插件任务配置的占位符文本
        getPluginTaskConfigPlaceholder(pluginName, key) {
          const placeholders = {
            aria2: {
              auto_download: "",
              pause: "",
              auto_delete_quark_files: ""
            },
            alist_strm_gen: {
              auto_gen: ""
            },
            emby: {
              try_match: "",
              media_id: "输入媒体 ID，留空则自动匹配，0 表示不刷新"
            }
          };
          return placeholders[pluginName]?.[key] || '';
        },

        // 检查插件配置是否被禁用
        isPluginConfigDisabled(task) {
          for (const pluginName of ['aria2', 'alist_strm_gen', 'emby']) {
            if (this.formData.plugin_config_mode[pluginName] === 'global') {
              return true;
            }
          }
          return false;
        },

        // 获取任务级插件配置的值（缺省时返回插件默认值）
        getTaskPluginValue(task, pluginName, key) {
          try {
            const addition = task.addition;
            if (addition && addition[pluginName] && key in addition[pluginName]) {
              return addition[pluginName][key];
            }
          } catch (e) {}
          return this.getPluginTaskConfig(pluginName)[key];
        },

        // 设置任务级插件配置的值（自动初始化缺失的配置对象）
        setTaskPluginValue(task, pluginName, key, value) {
          if (!task.addition) {
            task['addition'] = {};
          }
          if (!task.addition[pluginName]) {
            task.addition[pluginName] = { ...this.getPluginTaskConfig(pluginName) };
          }
          task.addition[pluginName][key] = value;
        },

        // 插件配置模式改变时的处理
        onPluginConfigModeChange(pluginName) {
          if (this.formData.plugin_config_mode[pluginName] === 'global') {
            // 切换到全局模式时，初始化全局配置
            if (!this.formData.global_plugin_config[pluginName]) {
              this.formData.global_plugin_config[pluginName] = { ...this.getPluginTaskConfig(pluginName) };
            }
          }
          
          // 更新新任务的配置，应用全局配置
          this.applyGlobalPluginConfig(this.newTask);
          
          // 更新影视发现页面创建任务的配置，应用全局配置
          if (this.createTask && this.createTask.taskData) {
            this.applyGlobalPluginConfig(this.createTask.taskData);
          }
        },

        // 全局插件配置改变时的处理
        onGlobalPluginConfigChange() {
          // 更新新任务的配置，应用全局配置
          this.applyGlobalPluginConfig(this.newTask);
          
          // 更新影视发现页面创建任务的配置，应用全局配置
          if (this.createTask && this.createTask.taskData) {
            this.applyGlobalPluginConfig(this.createTask.taskData);
          }
        },

        // 应用全局插件配置到任务
        applyGlobalPluginConfig(task) {
          if (!task.addition) {
            task.addition = {};
          }
          
          for (const pluginName of ['aria2', 'alist_strm_gen', 'emby']) {
            if (this.formData.plugin_config_mode[pluginName] === 'global') {
              // 应用全局配置到任务
              task.addition[pluginName] = { ...this.formData.global_plugin_config[pluginName] };
            }
          }
        },



        // 获取插件配置的悬停提示文本
        getPluginConfigTitle(task) {
          if (this.isPluginConfigDisabled(task)) {
            return `单个任务的插件配置，具体键值由插件定义，当前有部分插件使用了全局配置模式，在该模式下对应的配置选项将被锁定，若要修改配置，请前往系统配置页面进行操作，查阅Wiki了解详情`;
          }
          return "单个任务的插件配置，具体键值由插件定义，查阅Wiki了解详情";
        },

        // 获取创建任务时的插件配置悬停提示文本
        getCreateTaskPluginConfigTitle() {
          if (this.isPluginConfigDisabled(this.createTask.taskData)) {
            return `单个任务的插件配置，具体键值由插件定义，当前有部分插件使用了全局配置模式，在该模式下对应的配置选项将被锁定，若要修改配置，请前往系统配置页面进行操作，查阅Wiki了解详情`;
          }
          return "单个任务的插件配置，具体键值由插件定义，查阅Wiki了解详情";
        },

        // 获取Cookie状态悬停提示信息
        getCookieStatusTooltip(userInfo) {
          if (!userInfo) {
            return "账号未验证，请获取Cookie";
          }
          
          // 有昵称且账号激活
          if (userInfo.nickname && userInfo.is_active) {
            if (userInfo.has_mparam) {
              // 第一个账号支持转存和签到，其他账号只支持签到
              if (userInfo.index === 0) {
                return "账号已登录，支持转存和签到";
              } else {
                return "账号已登录，仅支持签到功能";
              }
            } else {
              // 第一个账号支持转存，其他账号不支持任何功能
              if (userInfo.index === 0) {
                return "账号已登录，仅支持转存功能";
              } else {
                return "账号已登录，不支持转存和签到";
              }
            }
          }
          
          // 有昵称但账号未激活
          if (userInfo.nickname && !userInfo.is_active) {
            return "账号已失效，请重新获取Cookie";
          }
          
          // 没有昵称但有移动端参数
          if (!userInfo.nickname && userInfo.has_mparam) {
            return "仅支持签到功能";
          }
          
          // 没有昵称也没有移动端参数
          return "账号未登录，请获取Cookie";
        },

        fetchUserInfo() {
          // 获取所有cookie对应的用户信息
          axios.get('/get_user_info')
            .then(response => {
              if (response.data.success) {
                this.userInfoList = response.data.data;
              }
            })
            .catch(error => {
              console.error('获取用户信息失败:', error);
            });
        },

        fetchAccountsDetail() {
          // 获取所有账号的详细信息，包括空间使用情况
          axios.get('/get_accounts_detail')
            .then(response => {
              if (response.data.success) {
                this.accountsDetail = response.data.data;
                // 纯签到账号可能被省略，使用后端返回的账号索引。
                const currentIndex = this.fileManager.selectedAccountIndex;
                if (this.accountsDetail.length && !this.accountsDetail.some(account => account.index === currentIndex)) {
                  this.fileManager.selectedAccountIndex = this.accountsDetail[0].index;
                  this.onAccountChange();
                }
              }
            })
            .catch(error => {
              console.error('获取账号详细信息失败:', error);
            });
        },

        // 迁移旧的localStorage数据到新格式（为每个账号单独存储目录）

        onAccountChange() {
          // 保存选中的账号索引到localStorage
          localStorage.setItem('quarkAutoSave_selectedAccountIndex', this.fileManager.selectedAccountIndex.toString());
          this.clearFileManagerSelection();

          // 获取新账号最后一次访问的目录
          const newAccountLastFolder = localStorage.getItem(`quarkAutoSave_fileManagerLastFolder_${this.fileManager.selectedAccountIndex}`) || 'root';

          // 切换账号时清除旧列表，避免新列表加载前选中旧账号的目录。
          Object.assign(this.fileManager, {
            currentPage: 1,
            gotoPage: 1,
            hasLoaded: false,
            listContext: null,
            fileList: [],
            paths: [],
            total: 0,
            totalPages: 1
          });
          this.loadFileListWithFallback(newAccountLastFolder);

          // 如果移动文件模态框正在显示，需要重新加载目录
          if ($('#fileSelectModal').hasClass('show')) {
            const modalType = document.getElementById('fileSelectModal').getAttribute('data-modal-type');
            if (modalType === 'move') {
              // 重置路径并重新加载根目录
              this.fileSelect.paths = [];
              this.getSavepathDetail(0);
            }
          }
        },

        onLibraryDirectoryMoved(source) {
          return this.onLibraryDirectoriesMoved({ account_index: source.account_index, source_fids: [source.source_fid] });
        },
        onLibraryDirectoriesMoved({ account_index, source_fids }) {
          const manager = this.fileManager;
          if (account_index !== manager.selectedAccountIndex) return;
          const movedFids = new Set(source_fids.map(String));
          const validSelections = manager.selectedFiles.filter(fid => !movedFids.has(String(fid)));
          if (validSelections.length !== manager.selectedFiles.length) {
            if (validSelections.length === 0) {
              this.clearFileManagerSelection();
            } else {
              manager.selectedFiles = validSelections;
              for (const fid of movedFids) delete manager.selectedFilesInfo[fid];
              manager.lastSelectedFileIndex = -1;
            }
          }
          manager.listContext = null;
          return this.refreshCurrentFolderCache();
        },

        refreshCurrentFolderCache(retryCount = 0) {
          const params = this.buildFileManagerApiParams({ force_refresh: true, timestamp: Date.now() });
          const requestId = ++this.fileManager.listRequestId;
          const isCurrent = () => requestId === this.fileManager.listRequestId && this.isCurrentFileManagerList(params);
          const retry = message => {
            if (!isCurrent()) return;
            if (retryCount < 2) {
              setTimeout(() => {
                if (isCurrent()) this.refreshCurrentFolderCache(retryCount + 1);
              }, 1000);
            } else {
              this.showToast(message);
            }
          };

          return axios.get('/file_list', { params })
            .then(({ data }) => {
              if (!isCurrent()) return;
              if (!data.success) {
                retry('刷新失败：' + data.message);
                return;
              }
              const lastPage = Math.max(1, Math.ceil(data.data.total / params.page_size));
              if (params.page > lastPage) {
                this.fileManager.currentPage = lastPage;
                return this.refreshCurrentFolderCache();
              }
              this.applyFileManagerList(data.data, params);
              this.detectFileManagerNamingMode();
            })
            .catch(error => {
              console.error('刷新缓存失败:', error);
              retry('刷新缓存失败，请稍后重试');
            });
        },
        // 获取指定文件夹的上级目录ID
        getParentFolderId(folderId) {
          // 如果是根目录，没有上级目录
          if (folderId === 'root' || folderId === '0') {
            return null;
          }

          // 如果是当前目录（源目录），从fileManager.paths中获取上级目录
          if (folderId === this.fileManager.currentFolder || folderId === (this.fileManager.currentFolder || "0")) {
            if (this.fileManager.paths.length === 0) {
              // 当前目录是根目录的直接子目录，上级是根目录
              return 'root';
            } else {
              // 当前目录的上级是paths中的最后一个目录
              return this.fileManager.paths[this.fileManager.paths.length - 1].fid;
            }
          }

          // 如果是目标目录，从fileSelect.paths中获取上级目录
          if (this.fileSelect.paths && this.fileSelect.paths.length > 0) {
            // 目标目录就是fileSelect.paths的最后一个目录，其上级目录是倒数第二个
            if (this.fileSelect.paths.length === 1) {
              // 目标目录是根目录的直接子目录
              return 'root';
            } else {
              // 目标目录的上级是paths中的倒数第二个目录
              return this.fileSelect.paths[this.fileSelect.paths.length - 2].fid;
            }
          } else {
            // 如果fileSelect.paths为空，说明目标目录是根目录，没有上级
            return null;
          }
        },
        // 刷新指定文件夹的缓存
        refreshFolderCache(folderId) {
          const requestedFolder = folderId || 'root';
          if (requestedFolder === (this.fileManager.currentFolder || 'root')) {
            return this.refreshCurrentFolderCache();
          }
          const params = this.buildFileManagerApiParams({ folder_id: requestedFolder, page: 1, force_refresh: true });
          return axios.get('/file_list', { params }).catch(error => {
            console.error('刷新文件夹缓存失败:', error);
          });
        },
        // 新建文件夹
        createNewFolder() {
          // 检查是否有文件正在编辑状态
          const editingFile = this.fileManager.fileList.find(file => file._editing);
          if (editingFile) {
            // 如果有其他文件正在编辑，先保存编辑状态
            this.saveRenameFile(editingFile);
            return;
          }

          // 生成带时间戳的文件夹名称
          const timestamp = new Date().toLocaleString('zh-CN', {
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit'
          }).replace(/[\/\s:]/g, '');
          const folderName = `新建文件夹 ${timestamp}`;

          // 调用后端API创建文件夹
          axios.post('/create_folder', {
            parent_folder_id: this.fileManager.currentFolder || '0',
            folder_name: folderName,
            account_index: this.fileManager.selectedAccountIndex
          })
            .then(response => {
              if (response.data.success) {
                // 创建成功，将新文件夹添加到文件列表
                const newFolder = response.data.data;

                // 设置编辑状态
                newFolder['_editing'] = true;
                newFolder['_editingName'] = newFolder.file_name;

                // 将新文件夹添加到列表开头（文件夹通常显示在前面）
                this.fileManager.fileList.unshift(newFolder);
                this.fileManager.total += 1;

                // 下一个tick后聚焦输入框并全选文本
                this.$nextTick(() => {
                  const input = this.$refs['renameInput_' + newFolder.fid];
                  if (input) {
                    input.focus();
                    input.select();
                  }
                });

                this.showToast('文件夹创建成功');
              } else {
                this.showToast(response.data.message || '创建文件夹失败');
              }
            })
            .catch(error => {
              console.error('创建文件夹失败:', error);
              this.showToast('创建文件夹失败');
            });
        },
        applyOverviewShareBans(byName) {
          try {
            if (!byName || !this.formData || !Array.isArray(this.formData.tasklist)) return;
            this.suppressConfigModifiedOnce = true;
            this.formData.tasklist.forEach(task => {
              if (!task) return;
              const name = task.taskname || task.task_name;
              if (!name) return;
              const ban = byName[name];
              if (ban && task.shareurl_ban !== ban) {
                task.shareurl_ban = ban;
              }
            });
            this.$nextTick(() => {
              this.suppressConfigModifiedOnce = true;
              this.configModified = false;
            });
          } catch (e) {}
        },
        loadOverviewTaskStats(refresh = false) {
          const reqKey = refresh ? 'refresh' : 'base';
          if (!this._overviewTaskStatsInflight) this._overviewTaskStatsInflight = {};
          if (this._overviewTaskStatsInflight[reqKey]) {
            return this._overviewTaskStatsInflight[reqKey];
          }
          const url = refresh ? '/overview_task_stats?refresh=1' : '/overview_task_stats';
          const promise = axios.get(url)
            .then(response => {
              if (response.data && response.data.success) {
                const d = response.data.data || {};
                this.overviewTaskStats = mapOverviewTaskStats(d);
                const byName = {};
                (d.failed_tasks || []).forEach(item => {
                  if (!item || !item.taskname) return;
                  byName[item.taskname] = item.shareurl_ban || '';
                });
                const errorByName = {};
                (d.error_tasks || []).forEach(item => {
                  if (!item || !item.taskname) return;
                  errorByName[item.taskname] = {
                    message: item.message || '',
                    occurred_at: item.occurred_at || null
                  };
                });
                this.overviewErrorByTaskName = errorByName;
                // 本地已修好链接的任务先不受旧验链结论支配：这里一次性过滤，
                // 运行按钮、待处理角标、展开面板的失效告警都从同一份数据取值
                Object.keys(this.shareBanClearedNames || {}).forEach(key => {
                  if (byName[key] !== undefined) delete byName[key];
                });
                this.overviewShareBanByTaskName = byName;
                this.overviewShareBanLoaded = true;
                this.applyOverviewShareBans(byName);
              }
            })
            .catch(error => {
              console.error('加载总览任务统计失败:', error);
              // 请求失败不能把首屏永远卡在「正在统计」：标记为已尝试，页面回落到
              // 现有的本地数据（首次失败就是默认 0），随后自动重试一次补齐。
              if (!this.overviewShareBanLoaded) {
                this.overviewShareBanLoaded = true;
                if (!this._overviewStatsRetried) {
                  this._overviewStatsRetried = true;
                  setTimeout(() => {
                    this.loadOverviewTaskStats(false);
                  }, 3000);
                }
              }
            })
            .finally(() => {
              if (this._overviewTaskStatsInflight) this._overviewTaskStatsInflight[reqKey] = null;
            });
          this._overviewTaskStatsInflight[reqKey] = promise;
          return promise;
        },
        // 换链修复后的自动重跑：后端跑完会推 task_error / manual_task_completed，
        // 但子进程耗时不定（转存几十集要好几分钟），这里再补一段有限次轮询兜底，
        // 保证「待处理」角标最终一定收敛，不依赖 SSE 是否连上。
        watchFixedTaskAutoRerun() {
          try {
            clearInterval(this._fixedTaskWatchTimer);
            const startedAt = Date.now();
            const maxWaitMs = 10 * 60 * 1000;
            this._fixedTaskWatchTimer = setInterval(() => {
              if (Date.now() - startedAt > maxWaitMs) {
                clearInterval(this._fixedTaskWatchTimer);
                this._fixedTaskWatchTimer = null;
                return;
              }
              this.loadOverviewTaskStats(false);
              if (this.activeTab === 'tasklist') {
                this.loadTaskLatestInfo().catch(() => {});
              }
            }, 20000);
          } catch (e) {}
        },
        // 总览统计刷新去抖：一轮任务会连续产生多条失败通知，合并成一次请求
        refreshOverviewTaskStatsDebounced() {
          try {
            clearTimeout(this._overviewStatsRefreshTimer);
            this._overviewStatsRefreshTimer = setTimeout(() => {
              this._overviewStatsRefreshTimer = null;
              this.loadOverviewTaskStats(false);
              if (this.activeTab === 'overview') {
                this.loadOverviewTransferStats();
              }
            }, 600);
          } catch (e) {}
        },
        // 总览页「待处理」预警条点击：跳到任务列表，筛出需要处理的失败任务
        showFailedTasks() {
          try {
            this.taskStatusFilter = 'failed';
            // 同时清掉可能把失败任务挡在外面的名称/任务筛选
            this.taskNameFilter = '';
            this.taskDirSelected = '';
            this.changeTab('tasklist');
          } catch (e) {}
        },
        // 任务列表：向服务端请求未完成任务的分享失效结果（浏览器不再逐条验链）
        checkShareUrlStatus() {
          if (this.activeTab !== 'tasklist') return;
          this.loadOverviewTaskStats(false).finally(() => {
            if (this.activeTab === 'tasklist') {
              this.loadOverviewTaskStats(true);
            }
          });
        },
        cleanTaskNameForSearch(taskName) {
          if (!taskName) return '';
          
          // 清理任务名称中的连续空格和特殊符号
          let cleanedName = taskName.replace(/\u3000/g, ' ').replace(/\t/g, ' ');
          cleanedName = cleanedName.replace(/\s+/g, ' ').trim();
          
          // 匹配常见的季数格式
          const seasonPatterns = [
            /^(.*?)[\s\.\-_]+S\d+$/i,  // 黑镜 - S07、折腰.S01、音你而来-S02
            /^(.*?)[\s\.\-_]+Season\s*\d+$/i,  // 黑镜 - Season 1
            /^(.*?)\s+S\d+$/i,  // 快乐的大人 S02
            /^(.*?)[\s\.\-_]+S\d+E\d+$/i,  // 处理 S01E01 格式
            /^(.*?)\s+第\s*\d+\s*季$/i,  // 处理 第N季 格式
            /^(.*?)[\s\.\-_]+第\s*\d+\s*季$/i,  // 处理 - 第N季 格式
            /^(.*?)\s+第[一二三四五六七八九十零]+季$/i,  // 处理 第一季、第二季 格式
            /^(.*?)[\s\.\-_]+第[一二三四五六七八九十零]+季$/i,  // 处理 - 第一季、- 第二季 格式
          ];
          
          for (const pattern of seasonPatterns) {
            const match = cleanedName.match(pattern);
            if (match) {
              let showName = match[1].trim();
              // 去除末尾可能残留的分隔符
              showName = showName.replace(/[\s\.\-_]+$/, '');
              return encodeURIComponent(showName);
            }
          }
          
          // 如果没有匹配到季数格式，执行原有的清理逻辑
          // 移除孤立的特殊符号
          cleanedName = cleanedName.replace(/\s*[-–—_]\s*$/, '');
          // 移除开头和结尾的特殊符号
          cleanedName = cleanedName.trim().replace(/^[-–—_\s]+|[-–—_\s]+$/g, '');
          
          return encodeURIComponent(cleanedName);
        },
        // 总览页：状态分布条宽度百分比（0 时给最小宽度 2% 以便显示）
        overviewStatusPercent(key) {
          try {
            const stats = this.overviewStats;
            const total = stats.statusCompleted + stats.statusAiring + stats.statusFinale +
                          stats.statusEnded + stats.statusUnmatched;
            if (!total) return '0%';
            const value = stats[key] || 0;
            if (value === 0) return '2%';
            return Math.round((value / total) * 100) + '%';
          } catch (e) { return '0%'; }
        },
        // 总览页：按时段生成问候语（时段变化时才更新，避免每分重渲染）
        updateOverviewGreeting() {
          try {
            const now = new Date();
            const h = now.getHours();
            let period = '', text = '', emoji = '';
            if (h >= 0 && h < 5) {
              period = 'late_night'; text = '夜深了，注意休息'; emoji = '🌛';
            } else if (h >= 5 && h < 9) {
              period = 'morning'; text = '早上好'; emoji = '🌅';
            } else if (h >= 9 && h < 12) {
              period = 'morning_late'; text = '上午好'; emoji = '☀️';
            } else if (h >= 12 && h < 14) {
              period = 'noon'; text = '中午好'; emoji = '🍚';
            } else if (h >= 14 && h < 18) {
              period = 'afternoon'; text = '下午好'; emoji = '🌤️';
            } else {
              period = 'evening'; text = '晚上好'; emoji = '🌙';
            }
            if (this.overviewGreeting.period === period) {
              return; // 时段未变化，保持现状
            }
            const weekDays = ['日', '一', '二', '三', '四', '五', '六'];
            const dateText = `${now.getFullYear()}年${now.getMonth() + 1}月${now.getDate()}日 星期${weekDays[now.getDay()]}`;
            this.overviewGreeting = { text, emoji, dateText, period };
          } catch (e) {}
        },
        // 总览页：加载转存记录统计
        loadOverviewTransferStats() {
          axios.get('/overview_transfer_stats').then(response => {
            if (response.data && response.data.success) {
              this.overviewTransferStats = response.data.data || this.overviewTransferStats;
            }
          }).catch(error => {
            console.error('加载总览转存统计失败:', error);
          });
          this.loadOverviewTaskStats(false);
        },
        changeTab(tab) {
          // 移动端不开放追剧日历（底部导航已去掉入口），这里回落总览：
          // 记忆的标签、旧链接、总览快捷入口都可能把窄屏带进日历页
          if (tab === 'calendar' && typeof window !== 'undefined' && window.innerWidth <= 767.98) {
            tab = 'overview';
          }
          this.activeTab = tab;
          // 在本地存储中保存当前标签页状态
          localStorage.setItem('quarkAutoSave_activeTab', tab);
          // 移动端：仅在侧边栏抽屉已展开时收起（点击导航项后关闭抽屉）；
          // 从总览快捷入口等非抽屉入口切换时抽屉本未展开，不应被打开
          if (window.innerWidth <= 768 && $('#sidebarMenu').hasClass('show')) {
            $('#sidebarMenu').collapse('hide')
          }

          // 切换到总览页：刷新问候语与转存统计
          if (tab === 'overview') {
            this.updateOverviewGreeting();
            this.loadOverviewTransferStats();
          }

          // 当切换到任务列表标签时刷新任务最新信息和元数据
          if (tab === 'tasklist') {
            // 并行加载数据，提高加载速度
            Promise.all([
              this.loadTaskLatestInfo().catch(err => {
                console.warn('加载任务最新信息失败:', err);
              }),
              this.loadTasklistMetadata().catch(err => {
                console.warn('加载任务列表元数据失败:', err);
              })
            ]).finally(() => {
              // 数据加载完成后启动后台监听，再检查未完成任务的分享链接
              this.startTasklistAutoWatch();
              this.checkShareUrlStatus();
            });
            
            // 该分支的系统性加载不应触发"未保存"提示
            try {
              this.suppressConfigModifiedOnce = true;
              // 异步队列尾部再置一次，覆盖可能的深层变更
              this.$nextTick(() => {
                this.suppressConfigModifiedOnce = true;
                this.configModified = false;
              });
            } catch (e) {}
          } else if (this.activeTab === 'tasklist') {
            // 离开任务列表页面时停止后台监听
            this.stopTasklistAutoWatch();
          }

          // 当切换到历史记录标签时加载数据
          if (tab === 'history') {
            this.loadHistoryRecords();
            // 加载所有任务名称用于筛选
            this.loadAllTaskNames();
          }

          // 当切换到文件整理标签时加载文件列表
          if (tab === 'filemanager') {
            this.restoreFileManagerPageSizeFromStorage();
            // 获取账号详细信息
            this.fetchAccountsDetail();
            this.loadFileListWithoutLoading(this.fileManager.currentFolder);
          }
          
          // 当切换到追剧日历标签时加载日历数据
          if (tab === 'calendar') {
            this.loadCalendarData();
            // 添加窗口大小变化监听器，自动调整列数
            this.addCalendarResizeListener();
          }
        },
        checkNewVersion() {
          // 移除本地版本中的v前缀
          const localVersionClean = this.version.replace(/^v/i, '');
          
          // 显示时也去掉v前缀
          this.versionTips = localVersionClean; 
          
          // 延迟检查版本，避免阻塞页面加载，并添加错误处理
          setTimeout(() => {
            // 已配置GitHub访问令牌时走服务端代理接口（避免匿名API限流），未配置则保持浏览器直连
            const hasToken = this.formData && this.formData.github_token && String(this.formData.github_token).trim();
            const versionApi = hasToken
              ? '/api/check_update'
              : 'https://api.github.com/repos/sisheng36/quark-auto-save-x/tags';
            axios.get(versionApi, {
              timeout: 5000, // 5秒超时
              validateStatus: function (status) {
                // 对于 403 rate limit 错误，静默处理，不抛出异常
                return status < 500;
              }
            })
              .then(response => {
                // 检查响应状态
                if (response.status === 403) {
                  // GitHub API rate limit，静默处理，不显示错误
                  return;
                }
                if (response.status !== 200 || !response.data || !Array.isArray(response.data) || response.data.length === 0) {
                  return;
                }
                
                const latestVersion = String(response.data[0].name || '').replace(/^v/i, ''); // 统一去除 v 前缀后比较
                
                // 使用处理后的版本号进行比较
                if (latestVersion && latestVersion !== localVersionClean) {
                  // 同水平显示新版本号（不用 sup 上标，避免与本地版本号错位）
                  this.versionTips += ` <i class="bi bi-arrow-right"></i> <span class="badge badge-pill badge-danger version-badge" title="检测到新版本，点击查看发布页">新版 ${latestVersion}</span>`;
                }
              })
              .catch(error => {
                // 静默处理错误，避免控制台污染（rate limit 等错误不影响功能）
                // 仅在调试模式下输出
                if (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') {
                  console.debug('版本检查失败（不影响功能）:', error.message);
                }
              });
          }, 2000); // 延迟2秒执行，避免阻塞页面初始加载
        },
        rememberLoadedTransferTasks(serverTasks) {
          this.transferRefreshAppliedId = ++this.transferRefreshId;
          serverTasks.forEach((serverTask, index) => {
            const localTask = this.formData.tasklist[index];
            if (localTask) {
              this.transferTaskSnapshots.set(localTask, {
                key: taskIdentity(serverTask),
                inputs: taskTransferInputs(localTask),
                policy: taskTransferPolicy(serverTask),
                destination: serverTask.transfer_destination || null
              });
            }
          });
        },
        replaceConfiguredTasklist(serverTasks) {
          this.suppressConfigModifiedOnce = true;
          this.formData.tasklist = serverTasks.map(taskForWrite);
          this.rememberLoadedTransferTasks(serverTasks);
        },
        getTaskTransferDestination(task) {
          const saved = this.transferTaskSnapshots.get(task);
          return saved && saved.inputs === taskTransferInputs(task) && saved.destination?.effective_save_path ? saved.destination : null;
        },
        getTaskTransferDestinationForDraft() {
          if (!this.createTask.isEditMode || this.createTask.editTaskIndex == null) return null;
          const saved = this.formData.tasklist[this.createTask.editTaskIndex];
          if (!saved || taskTransferInputs(saved) !== taskTransferInputs(this.createTask.taskData)) return null;
          return this.getTaskTransferDestination(saved);
        },
        isTaskTransferConfigChanged(task) {
          const saved = this.transferTaskSnapshots.get(task);
          return !!saved && saved.inputs !== taskTransferInputs(task);
        },
        async refreshTransferDestinations() {
          if (!this.configHasLoaded) return false;
          const id = ++this.transferRefreshId;
          try {
            const { data } = await axios.get('/data', { params: { _: Date.now() } });
            const serverTasks = data.data?.tasklist;
            if (!data.success || !Array.isArray(serverTasks)) return false;
            if (id < this.transferRefreshAppliedId) return false;
            this.transferRefreshAppliedId = id;
            const byKey = new Map(serverTasks.map(task => [taskIdentity(task), task]));
            for (const task of this.formData.tasklist) {
              const saved = this.transferTaskSnapshots.get(task);
              if (!saved?.key) continue;
              const remote = byKey.get(saved.key);
              this.transferTaskSnapshots.set(task, {
                ...saved,
                destination: remote && taskTransferPolicy(remote) === saved.policy ? remote.transfer_destination || null : null
              });
            }
            return true;
          } catch (error) {
            console.debug('刷新实际转存目录失败:', error.message);
            return false;
          }
        },
        async getTaskDestinationParams(task) {
          if (!this.formData.tasklist.includes(task) || this.isTaskTransferConfigChanged(task)) {
            this.showToast('请先保存原路径和分类设置');
            return null;
          }
          if (!await this.refreshTransferDestinations()) {
            this.showToast('无法核对实际转存目录，请稍后重试');
            return null;
          }
          const destination = this.formData.tasklist.includes(task) ? this.getTaskTransferDestination(task) : null;
          const saved = this.transferTaskSnapshots.get(task);
          if (!destination || !saved?.key) {
            this.showToast('实际转存目录待判定，请保存并运行任务');
            return null;
          }
          const [taskName, taskSavePath] = JSON.parse(saved.key);
          return {
            task_name: taskName,
            task_save_path: taskSavePath,
            save_path: destination.effective_save_path,
            account_index: 0
          };
        },
        async openTaskDestination(task, startWithPreview = false) {
          const params = await this.getTaskDestinationParams(task);
          if (!params) return;
          this.taskDestinationBrowser = {
            params,
            startWithPreview: startWithPreview && params.save_path !== '/',
            naming: {
              pattern: task.pattern || '',
              replace: task.replace || '',
              sequence_start: task.sequence_start || '',
              naming_mode: task.use_sequence_naming ? 'sequence' : (task.use_episode_naming ? 'episode' : 'regex'),
              include_folders: !task.use_sequence_naming && !task.use_episode_naming,
              filterwords: task.filterwords || ''
            }
          };
          $('#taskDestinationModal')
            .off('hidden.bs.modal.transferDestination')
            .on('hidden.bs.modal.transferDestination', () => { this.taskDestinationBrowser = null; })
            .modal('show');
        },
        validateTransferClassification(tasks = this.formData.tasklist) {
          const rules = this.formData.task_settings.transfer_classification?.rules || [];
          for (const [index, rule] of rules.entries()) {
            const name = String(rule.name || '').trim();
            if (!name || name === '.' || name === '..' || /[\/\\\x00-\x1f]/.test(name)) {
              throw new Error('第 ' + (index + 1) + ' 条分类规则需要填写有效的目录名称');
            }
            if (!Number.isSafeInteger(rule.priority)) throw new Error('分类规则「' + name + '」的优先级必须为整数');
            if (rule.media_type === 'all' && !rule.countries.length && !rule.languages.length && !rule.genres.length) {
              throw new Error('分类规则「' + name + '」至少需要填写一组条件');
            }
          }
          for (const task of tasks) {
            if (!isValidClassificationRoot(task.transfer_classification?.root, task.savepath)) {
              throw new Error('任务「' + task.taskname + '」的分类根目录必须是原保存路径或其上级目录');
            }
          }
        },
        validateDraftTransferClassification() {
          const tasks = this.formData.tasklist.slice();
          const index = this.createTask.editTaskIndex;
          if (this.createTask.isEditMode && index != null && tasks[index]) {
            tasks[index] = this.createTask.taskData;
          } else {
            tasks.push(this.createTask.taskData);
          }
          try {
            this.validateTransferClassification(tasks);
            return true;
          } catch (error) {
            this.createTask.error = error.message;
            return false;
          }
        },
        async postConfigUpdate() {
          this.validateTransferClassification();
          const tasks = this.formData.tasklist;
          const submitted = tasks.map(task => ({
            task,
            key: taskIdentity(task),
            inputs: taskTransferInputs(task),
            policy: taskTransferPolicy(task)
          }));
          const response = await axios.post('/update', { ...this.formData, tasklist: tasks.map(taskForWrite) });
          if (response.data.success) {
            this.transferRefreshAppliedId = ++this.transferRefreshId;
            for (const { task, key, inputs, policy } of submitted) {
              const previous = this.transferTaskSnapshots.get(task);
              this.transferTaskSnapshots.set(task, { key, inputs, policy, destination: previous?.inputs === inputs ? previous.destination : null });
            }
            void this.refreshTransferDestinations();
          }
          return response;
        },
        fetchData() {
          axios.get('/data')
            .then(response => {
              const config_data = response.data.data
              // cookie兼容
              if (typeof config_data.cookie === 'string')
                config_data.cookie = [config_data.cookie];
              // 添加星期预设和执行周期模式
              const serverTasks = (config_data.tasklist || []).map(task => {
                if (!task.hasOwnProperty('runweek')) {
                  task.runweek = [1, 2, 3, 4, 5, 6, 7];
                }
                // 确保execution_mode有默认值
                if (!task.hasOwnProperty('execution_mode')) {
                  task.execution_mode = config_data.execution_mode || 'manual';
                }
                
                // 格式化已有的警告信息
                if (task.shareurl_ban) {
                  const formattedError = this.formatShareUrlBanMessage(task.shareurl_ban);
                  if (formattedError) {
                    task.shareurl_ban = formattedError;
                  }
                }
                
                return task;
              });
              
              // 直接赋值，排序通过计算属性处理（属于系统性加载，抑制未保存提示）
              this.suppressConfigModifiedOnce = true;
              config_data.tasklist = serverTasks.map(taskForWrite);
              this.formData.tasklist = config_data.tasklist;
              this.snapshotTaskShareResourceIds();

              // 获取所有任务父目录
              this.formData.tasklist.forEach(item => {
                const parentDir = this.getParentDirectory(item.savepath)
                if (!this.taskDirs.includes(parentDir))
                  this.taskDirs.push(parentDir);
              });
              // 初始化新任务的插件配置，应用全局配置
              this.newTask.addition = { ...config_data.task_plugins_config_default };
              this.applyGlobalPluginConfig(this.newTask);
              // --- 新增：预加载追剧日历任务元数据，支持任务列表直接显示 season_counts / matched_status ---
              axios.get('/api/calendar/tasks')
                .then(res => {
                  if (res.data && res.data.success) {
                    this.setCalendarTasks(res.data.data.tasks);
                    // 同步任务列表可用类型集合（复用日历的类型热更新逻辑）
                    try {
                      const rawTypes = (res.data.data && res.data.data.content_types) || [];
                      // 与日历相同的排序：tv、anime、variety、documentary、movie、other（其他最后）
                      const known = ['tv','anime','variety','documentary','movie'];
                      const uniq = Array.from(new Set(rawTypes.filter(Boolean)));
                      const ordered = uniq.sort((a,b) => {
                        const ia = known.indexOf(a); const ib = known.indexOf(b);
                        if (ia === -1 && ib === -1) return 0;
                        if (ia === -1) return 1;
                        if (ib === -1) return -1;
                        return ia - ib;
                      });
                      this.tasklist.contentTypes = ordered;
                      // 校验已选项有效性
                      const validSet = ['all', ...ordered];
                      if (!validSet.includes(this.tasklist.selectedType)) {
                        this.tasklist.selectedType = 'all';
                      }
                    } catch (e) { this.tasklist.contentTypes = []; }
                  } else {
                    this.setCalendarTasks([]);
                    this.tasklist.contentTypes = [];
                  }
                })
                .catch(() => {
                  this.setCalendarTasks([]);
                  this.tasklist.contentTypes = [];
                });
              // 确保source配置存在
              if (!config_data.source) {
                config_data.source = {};
              }
              if (!config_data.source.cloudsaver) {
                config_data.source.cloudsaver = {
                  server: "",
                  username: "",
                  password: "",
                  token: ""
                };
              }
              // 确保剧集识别模式存在
              if (!config_data.episode_patterns) {
                config_data.episode_patterns = [];
              }
              // 确保电视节目任务识别关键词存在
              if (!Array.isArray(config_data.tv_show_keywords)) {
                config_data.tv_show_keywords = [];
              }
              // 确保任务设置存在
              if (!config_data.task_settings) {
                config_data.task_settings = {
                  movie_save_path: "电影目录前缀/片名 (年份)",
                  tv_save_path: "剧集目录前缀/剧名 (年份)/剧名 - S季数",
                  anime_save_path: "动画目录前缀/剧名 (年份)/剧名 - S季数",
                  variety_save_path: "综艺目录前缀/剧名 (年份)/剧名 - S季数",
                  documentary_save_path: "纪录片目录前缀/剧名 (年份)/剧名 - S季数",
                  movie_naming_pattern: "^(.*)\\.([^.]+)",
                  movie_naming_replace: "片名 (年份).\\2",
                  tv_naming_rule: "剧名 - S季数E[]",
                  tv_ignore_extension: true,
                  subtitle_naming_rule: "zh",
                  subtitle_add_language_code: false,
                  search_preferred_sharers: "",
                  search_blocked_sharers: "",
                  filterwords: "",
                  auto_search_resources: "enabled",
                  auto_search_resources_on_edit: "enabled",
                  auto_extract_archive: "disabled"
                };
              }
              const classification = config_data.task_settings.transfer_classification;
              if (!classification || !Array.isArray(classification.rules)) {
                config_data.task_settings.transfer_classification = makeDefaultTransferClassification();
              }
              // 确保电影命名规则字段存在，只在字段不存在时设置默认值，允许用户设置为空字符串
              if (config_data.task_settings.movie_naming_pattern === undefined) {
                config_data.task_settings.movie_naming_pattern = "^(.*)\\.([^.]+)";
              }
              if (config_data.task_settings.movie_naming_replace === undefined) {
                config_data.task_settings.movie_naming_replace = "片名 (年份).\\2";
              }
              // 确保电视忽略后缀设置存在
              if (config_data.task_settings.tv_ignore_extension === undefined) {
                config_data.task_settings.tv_ignore_extension = true;
              }
              // 为字幕命名规则添加默认值（向后兼容）
              if (config_data.task_settings.subtitle_naming_rule === undefined) {
                config_data.task_settings.subtitle_naming_rule = "zh";
              }
              if (config_data.task_settings.subtitle_add_language_code === undefined) {
                config_data.task_settings.subtitle_add_language_code = false;
              }
              if (config_data.task_settings.search_preferred_sharers === undefined) {
                config_data.task_settings.search_preferred_sharers = "";
              }
              if (config_data.task_settings.search_blocked_sharers === undefined) {
                config_data.task_settings.search_blocked_sharers = "";
              }
              if (config_data.task_settings.filterwords === undefined) {
                config_data.task_settings.filterwords = "";
              }
              // 确保自动搜索资源设置存在
              if (!config_data.task_settings.auto_search_resources) {
                config_data.task_settings.auto_search_resources = "enabled";
              }
              // 确保编辑任务时自动搜索资源设置存在
              if (!config_data.task_settings.auto_search_resources_on_edit) {
                config_data.task_settings.auto_search_resources_on_edit = "enabled";
              }
              // 确保自动解压压缩文件设置存在
              if (!config_data.task_settings.auto_extract_archive) {
                config_data.task_settings.auto_extract_archive = "disabled";
              }
              // 确保按钮显示配置存在
              if (!config_data.button_display) {
                config_data.button_display = {
                  run_task: "always",
                  delete_task: "always",
                  refresh_plex: "always",
                  refresh_alist: "always",
                  season_counts: "always",
                  latest_update_date: "always",
                  task_progress: "always",
                  show_status: "always",
                  latest_transfer_file: "always",
                  today_update_indicator: "always"
                };
              }
              if (!config_data.button_display.season_counts) {
                config_data.button_display.season_counts = "always";
              }
              if (!config_data.button_display.task_progress) {
                config_data.button_display.task_progress = "always";
              }
              if (!config_data.button_display.show_status) {
                config_data.button_display.show_status = "always";
              }
              // 确保最近更新日期配置存在（向后兼容）
              if (!config_data.button_display.latest_update_date) {
                config_data.button_display.latest_update_date = "always";
              }
              // 确保最近转存文件配置存在（向后兼容）
              if (!config_data.button_display.latest_transfer_file) {
                config_data.button_display.latest_transfer_file = "always";
              }
              // 确保当日更新图标配置存在（向后兼容）
              if (!config_data.button_display.today_update_indicator) {
                config_data.button_display.today_update_indicator = "always";
              }
              // 确保显示顺序配置存在
              if (!config_data.button_display_order || !Array.isArray(config_data.button_display_order)) {
                config_data.button_display_order = [
                  "refresh_plex",
                  "refresh_alist",
                  "run_task",
                  "delete_task",
                  "latest_transfer_file",
                  "season_counts",
                  "latest_update_date",
                  "task_progress",
                  "show_status",
                  "today_update_indicator"
                ];
              }
              // 确保文件整理性能配置存在
              if (!config_data.file_performance) {
                config_data.file_performance = {
                  api_page_size: 200,
                  cache_expire_time: 30,
                  discovery_items_count: 30
                };
              } else {
                // 确保必要的字段存在，移除废弃的字段
                if (!config_data.file_performance.api_page_size) {
                  config_data.file_performance.api_page_size = 200;
                }
                if (!config_data.file_performance.cache_expire_time) {
                  config_data.file_performance.cache_expire_time = 30;
                }
                if (!config_data.file_performance.discovery_items_count) {
                  config_data.file_performance.discovery_items_count = 30;
                }
                // 移除废弃的字段
                delete config_data.file_performance.large_page_size;
                delete config_data.file_performance.cache_cleanup_interval;
              }
              // 确保性能设置存在并补默认值（单位：秒）
              if (!config_data.performance) {
                config_data.performance = {
                  calendar_refresh_interval_seconds: 21600,
                  aired_refresh_time: "00:00",
                  runtime_log_display_days: 1,
                  cloud_unarchive_timeout_seconds: 100,
                  emby_library_refresh_interval_seconds: 21600,
                  feiniu_library_refresh_interval_seconds: 21600
                };
              } else {
                if (config_data.performance.calendar_refresh_interval_seconds === undefined || config_data.performance.calendar_refresh_interval_seconds === null) {
                  config_data.performance.calendar_refresh_interval_seconds = 21600;
                }
                if (config_data.performance.aired_refresh_time === undefined || config_data.performance.aired_refresh_time === null) {
                  config_data.performance.aired_refresh_time = "00:00";
                }
                if (config_data.performance.runtime_log_display_days === undefined || config_data.performance.runtime_log_display_days === null) {
                  config_data.performance.runtime_log_display_days = 1;
                }
                if (config_data.performance.cloud_unarchive_timeout_seconds === undefined || config_data.performance.cloud_unarchive_timeout_seconds === null) {
                  config_data.performance.cloud_unarchive_timeout_seconds = 100;
                }
                if (config_data.performance.emby_library_refresh_interval_seconds === undefined || config_data.performance.emby_library_refresh_interval_seconds === null) {
                  config_data.performance.emby_library_refresh_interval_seconds = 21600;
                }
                if (config_data.performance.feiniu_library_refresh_interval_seconds === undefined || config_data.performance.feiniu_library_refresh_interval_seconds === null) {
                  config_data.performance.feiniu_library_refresh_interval_seconds = 21600;
                }
              }
              // 确保execution_mode有默认值
              if (!config_data.execution_mode) {
                config_data.execution_mode = 'manual';
              }
              // 后端加载配置属于系统性赋值，不应触发未保存提示
              this.suppressConfigModifiedOnce = true;
              this.formData = config_data;
              this.rememberLoadedTransferTasks(serverTasks);
              
              setTimeout(() => {
                this.configModified = false;
              }, 100);
              this.configHasLoaded = true;

              // 加载任务最新信息（包括记录和文件）；分享验链等到元数据就绪后再做
              this.loadTaskLatestInfo();
            })
            .catch(error => {
              // 错误处理
            });
        },
        handleKeyDown(event) {
          if (event.ctrlKey || event.metaKey) {
            if (event.keyCode === 83 || event.key === 's') {
              event.preventDefault();
              this.saveConfig();
            } else if (event.keyCode === 82 || event.key === 'r') {
              event.preventDefault();
              this.runScriptNow();
            }
          }
        },
        handleBeforeUnload(e) {
          if (this.configModified) {
            e.preventDefault();
            e.returnValue = '配置已修改但未保存，确定要离开吗？';
            return e.returnValue;
          }
        },
        async saveConfig() {
          // WebUI 账号：禁止保存空的用户名或密码
          const webui = this.formData.webui || {};
          const webuiUsername = String(webui.username ?? '').trim();
          const webuiPassword = String(webui.password ?? '').trim();
          if (!webuiUsername && !webuiPassword) {
            this.showToast('用户名和密码不能为空');
            return;
          }
          if (!webuiUsername) {
            this.showToast('用户名不能为空');
            return;
          }
          if (!webuiPassword) {
            this.showToast('密码不能为空');
            return;
          }

          // 保存前处理每个任务的命名模式
          if (this.formData.tasklist && this.formData.tasklist.length > 0) {
            this.formData.tasklist.forEach(task => {
              // 如果是顺序命名模式，确保sequence_naming字段已正确设置
              if (task.use_sequence_naming && task.pattern && task.pattern.includes('{}')) {
                task.sequence_naming = task.pattern;
              }
              // 如果是剧集命名模式，确保episode_naming字段已正确设置
              if (task.use_episode_naming && task.pattern) {
                if (task.pattern === "[]" || task.pattern.includes('[]')) {
                  task.episode_naming = task.pattern;
                }
              }
              
              // 应用全局插件配置
              this.applyGlobalPluginConfig(task);
            });
            try {
              await this.prepareAllTasksShareMetadataForSave();
            } catch (e) {
              console.warn('更新任务分享元数据失败:', e);
            }
          }
          
          return this.postConfigUpdate()
            .then(response => {
              if (response.data.success) {
                this.configModified = false;
                this.snapshotTaskShareResourceIds();
                // 使用Toast通知替代alert
                this.showToast(response.data.message);
                // 保存成功后更新用户信息
                this.fetchUserInfo();
                
                // 保存成功后触发热更新
                this.triggerTasklistHotUpdate();
                // 本地修复分享链接时只清了前端内存里的失效标记，配置里那一条早被 JSON 丢弃，
                // 服务端仍按旧结论报 failed_tasks，所以要重新验链；先清空标记表，
                // 让 server 的新结论（包括仍然失效）能如实落到按钮和角标上
                try {
                  this.shareBanClearedNames = {};
                  this.checkShareUrlStatus();
                } catch (e) {}
                // 换链修复的任务后端会自动重跑一次：这里持续盯着「待处理」统计，
                // 让任务跑通后角标/预警条自己消失，不用手动切标签页刷新。
                try {
                  const rerunTasks = Array.isArray(response.data.auto_rerun_tasks)
                    ? response.data.auto_rerun_tasks.filter(Boolean)
                    : [];
                  if (rerunTasks.length > 0) {
                    const more = rerunTasks.length > 3 ? ` 等 ${rerunTasks.length} 个` : "";
                    this.showToast("已修复分享链接，后台正在自动重跑：" + rerunTasks.slice(0, 3).join("、") + more);
                    this.watchFixedTaskAutoRerun();
                  }
                } catch (e) {}
                return true;
              } else {
                // 错误信息仍然使用alert，确保用户看到
                alert(response.data.message);
                return false;
              }
            })
            .catch(error => {
              // 错误处理
              alert("保存失败: " + (error.response?.data?.message || error.message || "未知错误"));
            });
        },
        addCookie() {
          this.formData.cookie.push("");
          // 添加cookie后，添加一个空的用户信息占位
          this.userInfoList.push({
            index: this.userInfoList.length,
            nickname: "",
            is_active: false
          });
        },
        removeCookie(index) {
          if (this.formData.cookie.length <= 1) return;
          if (this.formData.cookie[index] == "" || confirm("确定要删除吗？")) {
            this.formData.cookie.splice(index, 1);
            // 删除对应的用户信息
            if (this.userInfoList.length > index) {
              this.userInfoList.splice(index, 1);
              // 更新剩余用户信息的索引
              this.userInfoList.forEach((user, idx) => {
                user.index = idx;
              });
            }
          }
        },
        addPush() {
          let key = prompt("增加的键名", "");
          if (key != "" && key != null)
            this.formData.push_config[key] = "";
        },
        removePush(key) {
          if (Object.keys(this.formData.push_config).length <= 1) return;
          if (confirm("确定要删除吗？"))
            delete this.formData.push_config[key];
        },
        addTask() {
          if (!this.formData.tasklist) 
            this.formData.tasklist = [];
          let newTask = { ...this.newTask };

          // 如果有上一个任务，继承保存路径和命名规则
          if (this.formData.tasklist.length > 0) {
            // 使用新的筛选逻辑：根据当前视图筛选条件获取对应类型中编号最大的任务
            const lastTask = this.getLastTaskByCurrentFilter();
            if (lastTask) {
              newTask.savepath = lastTask.savepath || "";
              newTask.pattern = lastTask.pattern || "";
              
              // 继承命名规则选择模式
              newTask.use_sequence_naming = lastTask.use_sequence_naming || false;
              newTask.use_episode_naming = lastTask.use_episode_naming || false;
              newTask.sequence_naming = lastTask.sequence_naming || "";
              newTask.episode_naming = lastTask.episode_naming || "";
              newTask.replace = lastTask.replace || "";
            }
          }

          // 根据当前视图筛选条件设置新任务的内容类型
          if (this.tasklist && this.tasklist.selectedType && this.tasklist.selectedType !== 'all') {
            // 确保 calendar_info 结构存在
            if (!newTask.calendar_info) {
              newTask.calendar_info = {};
            }
            if (!newTask.calendar_info.extracted) {
              newTask.calendar_info.extracted = {};
            }
            // 设置内容类型
            newTask.calendar_info.extracted.content_type = this.tasklist.selectedType;
            newTask.content_type = this.tasklist.selectedType;
          }

          // 应用全局插件配置到新任务
          this.applyGlobalPluginConfig(newTask);

          // 给新任务添加临时标识，用于后续定位
          newTask.__isNewlyAdded = true;
          this.formData.tasklist.push(newTask)
          const originalIndex = this.formData.tasklist.length - 1;
          
          // 清除之前任务的搜索记录，避免影响新任务
          this.smart_param.taskSuggestions = {
            success: false,
            data: []
          };
          
          // 等Vue更新DOM后，自动展开新添加的任务
          this.$nextTick(() => {
            // 找到新任务在排序后列表中的位置
            const sortedIndex = this.sortedTasklist.findIndex(task => task.__isNewlyAdded);
            if (sortedIndex !== -1) {
              // 展开新任务的编辑模块
              this.taskExpandState[sortedIndex] = true;
              // 滚动到新任务位置
              this.scrollToX();
              // 移除临时标识
              delete newTask.__isNewlyAdded;
            }
          });
        },
        focusTaskname(index, task) {
          // 构造“任务聚焦上下文键”：
          // - 列表视图：按任务真实索引区分
          // - 模态框编辑：按被编辑任务索引区分
          // - 模态框创建：单独上下文
          let nextFocusContextKey = '';
          if (index === -1) {
            nextFocusContextKey = this.createTask.isEditMode
              ? `modal-edit-${this.createTask.editTaskIndex}`
              : 'modal-create';
          } else {
            nextFocusContextKey = `list-${index}`;
          }

          // 与列表视图一致：仅当切换到“其他任务”时清空搜索记录；
          // 同一任务内仅收起/展开或再次聚焦，不清空结果。
          if (this.smart_param.focusContextKey !== nextFocusContextKey) {
            this.smart_param.taskSuggestions = {
              success: false,
              data: []
            };
          }

          this.smart_param.focusContextKey = nextFocusContextKey;
          this.smart_param.index = index
          this.smart_param.origin_savepath = task.savepath
          const regex = new RegExp(`/${task.taskname.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(/|$)`)
          if (task.savepath.includes('TASKNAME')) {
            this.smart_param.savepath = task.savepath;
          } else if (task.savepath.match(regex)) {
            this.smart_param.savepath = task.savepath.replace(task.taskname, 'TASKNAME');
          } else {
            this.smart_param.savepath = undefined;
          }
        },
        // Sxx季数信息和格式同步工具函数

        // 保存路径变化时的处理函数
        onSavepathChange(index, task) {
          // 同步Sxx和格式到命名规则
          if (task.pattern) {
            task.pattern = this.syncFormatFromSavepath(task.savepath, task.pattern);

            // 同步到相关的命名规则字段
            if (task.use_sequence_naming && task.sequence_naming) {
              task.sequence_naming = this.syncFormatFromSavepath(task.savepath, task.sequence_naming);
            }
            if (task.use_episode_naming && task.episode_naming) {
              task.episode_naming = this.syncFormatFromSavepath(task.savepath, task.episode_naming);
            }
          }
        },

        // 命名规则变化时的处理函数
        onPatternChange(index, task) {
          // 从命名规则同步格式到保存路径
          if (task.savepath) {
            task.savepath = this.syncFormatFromNamingToSavepath(task.pattern, task.savepath);
          }
        },

        // 从命名规则提取格式信息并应用到保存路径的辅助函数
        syncFormatFromNamingToSavepath(namingPattern, savepath) {
          if (!namingPattern || !savepath) return savepath;
          // 保持原有简单方向：只做季数同步（命名规则 -> 保存路径）
          // 先按模板提取季数，提取不到再按通用模式兜底
          const namingTemplate = this.getTvNamingRuleTemplate();
          const varsFromNaming = this.extractVariablesByTemplate(namingPattern, namingTemplate);
          const seasonFromNaming = this.pickFirstValidSeasonNumber([
            varsFromNaming.seasonNumber,
            this.extractSeasonNumber(namingPattern)
          ], '');
          if (!seasonFromNaming) return savepath;

          return this.replaceSeasonNumberInSavepath(savepath, seasonFromNaming);
        },

        // 获取剧集保存路径模板（未设置时回退默认模板）
        getTvSavePathTemplate() {
          const taskSettings = this.formData.task_settings || {};
          const template = (taskSettings.tv_save_path || "").trim();
          const defaultTemplate = "剧集目录前缀/剧名 (年份)/剧名 - S季数";
          return template || defaultTemplate;
        },

        // 获取电视命名规则模板（未设置时回退默认模板）
        getTvNamingRuleTemplate() {
          const taskSettings = this.formData.task_settings || {};
          const template = (taskSettings.tv_naming_rule || "").trim();
          const defaultTemplate = "剧名 - S季数E[]";
          return template || defaultTemplate;
        },

        // 从模板构建变量提取正则
        buildTemplateVariableRegex(template) {
          if (!template || typeof template !== "string") return null;
          const tokenRegex = /(剧名|年份|季数)/g;
          const tokenPatterns = {
            剧名: "(.+?)",
            年份: "(\\d{4})",
            季数: "(\\d{1,3})"
          };

          let match;
          let lastIndex = 0;
          let pattern = "^";
          const tokenOrder = [];

          while ((match = tokenRegex.exec(template)) !== null) {
            const token = match[1];
            const start = match.index;
            const literal = template.slice(lastIndex, start);
            pattern += literal.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
            pattern += tokenPatterns[token];
            tokenOrder.push(token);
            lastIndex = start + token.length;
          }

          pattern += template.slice(lastIndex).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
          pattern += "$";

          if (tokenOrder.length === 0) return null;
          return { regex: new RegExp(pattern, "i"), tokenOrder };
        },

        // 按模板从文本中提取变量（剧名/年份/季数）
        extractVariablesByTemplate(text, template) {
          if (!text || !template) return {};
          const compiled = this.buildTemplateVariableRegex(template);
          if (!compiled) return {};

          const matched = String(text).match(compiled.regex);
          if (!matched) return {};

          const vars = {};
          compiled.tokenOrder.forEach((token, idx) => {
            const value = matched[idx + 1];
            if (value === undefined) return;
            if (token === "剧名" && !vars.showName) vars.showName = value;
            if (token === "年份" && !vars.year) vars.year = value;
            if (token === "季数" && !vars.seasonNumber) vars.seasonNumber = value;
          });
          return vars;
        },

        // 从保存路径（按用户模板）提取变量
        extractVariablesFromSavepathByTemplate(savepath, template) {
          if (!savepath || !template) return {};
          const templateParts = String(template).split('/').map(part => (part || '').trim()).filter(part => part !== '');
          const saveParts = String(savepath).split('/');
          if (!templateParts.length || !saveParts.length) return {};

          const prefixParts = this.getStaticPrefixPartsFromTemplate(template);
          const suffixTemplates = templateParts.slice(prefixParts.length);
          if (!suffixTemplates.length) return {};

          // 以模板前缀对齐；若前缀不匹配则不做模板解析
          const prefixMatched = prefixParts.every((part, idx) => saveParts[idx] === part);
          if (!prefixMatched) return {};

          const candidateParts = saveParts.slice(prefixParts.length, prefixParts.length + suffixTemplates.length);
          if (candidateParts.length === 0) return {};

          const vars = {};
          suffixTemplates.forEach((segmentTemplate, idx) => {
            if (idx >= candidateParts.length) return; // 允许按已存在层级做部分提取
            const segmentValue = candidateParts[idx] || '';
            const segmentVars = this.extractVariablesByTemplate(segmentValue, segmentTemplate);
            if (segmentVars.showName && !vars.showName) vars.showName = segmentVars.showName;
            if (segmentVars.year && !vars.year) vars.year = segmentVars.year;
            if (segmentVars.seasonNumber && !vars.seasonNumber) vars.seasonNumber = segmentVars.seasonNumber;
          });

          return vars;
        },

        // 从文本中提取季数（支持 S01 / Season 01 / 第1季 / 01）
        extractSeasonNumber(text) {
          if (!text) return null;
          const value = String(text);

          const patterns = [
            /S(\d{1,3})/i,
            /Season\s*(\d{1,3})/i,
            /第\s*(\d{1,3})\s*季/i
          ];

          for (const pattern of patterns) {
            const match = value.match(pattern);
            if (match && match[1]) {
              return match[1];
            }
          }

          // 兜底：若整个目录名是纯数字，也视为季数（如 "01"）
          const pureNumber = value.trim().match(/^(\d{1,3})$/);
          if (pureNumber && pureNumber[1]) {
            return pureNumber[1];
          }

          // 兜底：匹配末尾以分隔符连接的季数（如 "剧名 - 02"、"剧名_2"、"剧名.12"）
          const trailingNumber = value.trim().match(/(?:[\s\.\-_])(\d{1,3})$/);
          if (trailingNumber && trailingNumber[1]) {
            return trailingNumber[1];
          }

          return null;
        },

        // 规范化季数（统一为两位，非法值回退默认值）
        normalizeSeasonNumber(seasonValue, defaultValue = '01') {
          if (seasonValue === undefined || seasonValue === null) return defaultValue;
          const raw = String(seasonValue).trim();
          if (!/^\d{1,3}$/.test(raw)) return defaultValue;
          const num = parseInt(raw, 10);
          if (!Number.isFinite(num) || num <= 0) return defaultValue;
          return String(num).padStart(2, '0');
        },

        // 从候选列表中取第一个有效季数
        pickFirstValidSeasonNumber(candidates = [], defaultValue = '01') {
          for (const candidate of candidates) {
            const normalized = this.normalizeSeasonNumber(candidate, '');
            if (normalized) return normalized;
          }
          return defaultValue;
        },

        // 统一解析任务当前季数（用于任务名/保存路径/命名规则三方同步）
        resolveTaskSeasonNumber(task, defaultValue = '01') {
          if (!task) return defaultValue;
          const pathParts = String(task.savepath || '').split('/');
          const lastPart = pathParts.length > 0 ? pathParts[pathParts.length - 1] : '';
          const prevPart = pathParts.length > 1 ? pathParts[pathParts.length - 2] : '';
          const varsFromPath = this.extractVariablesFromSavepathByTemplate(task.savepath || '', this.getTvSavePathTemplate());

          return this.pickFirstValidSeasonNumber([
            varsFromPath.seasonNumber,
            this.extractSeasonNumber(lastPart),
            this.extractSeasonNumber(prevPart),
            this.extractSeasonNumber(task.pattern || '')
          ], defaultValue);
        },

        // 按目标字符串当前样式替换季数，保留用户命名格式
        replaceSeasonNumberByStyle(targetValue, seasonNumber) {
          if (!targetValue || !seasonNumber) return targetValue;
          const paddedSeason = this.normalizeSeasonNumber(seasonNumber, '01');

          if (/S\d{1,3}/i.test(targetValue)) {
            return targetValue.replace(/S\d{1,3}/i, 'S' + paddedSeason);
          }
          if (/Season\s*\d{1,3}/i.test(targetValue)) {
            return targetValue.replace(/Season\s*\d{1,3}/i, 'Season ' + paddedSeason);
          }
          if (/第\s*\d{1,3}\s*季/i.test(targetValue)) {
            return targetValue.replace(/第\s*\d{1,3}\s*季/i, '第' + parseInt(paddedSeason, 10) + '季');
          }

          return targetValue;
        },

        // 按保存路径分段样式替换季数（优先最后一级，再尝试倒数第二级）
        replaceSeasonNumberInSavepath(savepath, seasonNumber) {
          if (!savepath || !seasonNumber) return savepath;
          const pathParts = String(savepath).split('/');
          if (pathParts.length === 0) return savepath;

          const replaceInPart = (part, season) => {
            if (!part) return part;
            const padded = this.normalizeSeasonNumber(season, '01');

            if (/S\d{1,3}/i.test(part)) {
              return part.replace(/S\d{1,3}/i, 'S' + padded);
            }
            if (/Season\s*\d{1,3}/i.test(part)) {
              return part.replace(/Season\s*\d{1,3}/i, 'Season ' + padded);
            }
            if (/第\s*\d{1,3}\s*季/i.test(part)) {
              return part.replace(/第\s*\d{1,3}\s*季/i, '第' + parseInt(padded, 10) + '季');
            }
            if (/^\d{1,3}$/.test(part.trim())) {
              return padded;
            }
            // 支持 "剧名 - 02" 这类尾部纯季数样式
            if (/(.+?)([\s\.\-_])(\d{1,3})$/.test(part.trim())) {
              return part.replace(/([\s\.\-_])(\d{1,3})$/, '$1' + padded);
            }
            return part;
          };

          // 优先最后一级
          const lastIdx = pathParts.length - 1;
          const lastUpdated = replaceInPart(pathParts[lastIdx], seasonNumber);
          if (lastUpdated !== pathParts[lastIdx]) {
            pathParts[lastIdx] = lastUpdated;
            return pathParts.join('/');
          }

          // 再尝试倒数第二级
          if (pathParts.length >= 2) {
            const prevIdx = pathParts.length - 2;
            const prevUpdated = replaceInPart(pathParts[prevIdx], seasonNumber);
            if (prevUpdated !== pathParts[prevIdx]) {
              pathParts[prevIdx] = prevUpdated;
              return pathParts.join('/');
            }
          }

          return savepath;
        },

        // 从保存路径提取格式信息并应用到命名规则的辅助函数
        syncFormatFromSavepath(savepath, namingPattern) {
          if (!savepath || !namingPattern) return namingPattern;
          // 保持原有简单方向：只做季数同步（保存路径 -> 命名规则）
          // 先按模板提取季数，提取不到再按通用模式兜底
          const saveTemplate = this.getTvSavePathTemplate();
          const varsFromPath = this.extractVariablesFromSavepathByTemplate(savepath, saveTemplate);
          const pathParts = String(savepath).split('/');
          const lastPart = pathParts.length > 0 ? pathParts[pathParts.length - 1] : '';
          const prevPart = pathParts.length > 1 ? pathParts[pathParts.length - 2] : '';
          const seasonFromSavepath = this.pickFirstValidSeasonNumber([
            varsFromPath.seasonNumber,
            this.extractSeasonNumber(lastPart),
            this.extractSeasonNumber(prevPart)
          ], '');
          if (!seasonFromSavepath) return namingPattern;

          return this.replaceSeasonNumberByStyle(namingPattern, seasonFromSavepath);
        },

        getTVShowKeywords() {
          const builtInKeywords = ["电视", "节目", "剧", "动漫", "动画", "番", "综艺", "真人秀", "TV", "Tv", "tv", "Series", "series", "Show", "show"];
          const customKeywords = Array.isArray(this.formData.tv_show_keywords)
            ? this.formData.tv_show_keywords.map(keyword => (keyword || '').trim()).filter(keyword => keyword !== '')
            : [];
          return [...new Set([...builtInKeywords, ...customKeywords])];
        },

        // 判断目录名是否是可替换变量（用于提取用户配置中的保存路径前缀）
        isDynamicPathSegment(segment) {
          if (!segment) return false;
          const normalized = String(segment).trim();
          if (normalized === "") return false;
          return /(剧名|片名|年份|季数|目录前缀|\[\]|\{\})/i.test(normalized);
        },

        // 从电视类保存路径模板中提取静态前缀目录
        getStaticPrefixPartsFromTemplate(template) {
          if (!template || typeof template !== "string") return [];
          const parts = template.split('/').map(part => (part || '').trim()).filter(part => part !== '');
          const prefixParts = [];

          for (const part of parts) {
            if (this.isDynamicPathSegment(part)) {
              break;
            }
            prefixParts.push(part);
          }

          return prefixParts;
        },

        // 计算电视节目智能填充的保护层级（避免覆盖用户设置的路径前缀/关键词目录）
        getTvPathProtectionDepth(savepath) {
          if (!savepath || typeof savepath !== "string") return 0;
          const pathParts = savepath.split('/');
          let protectionDepth = 0;

          // 1) 保护任务设置中的电视类保存路径前缀
          const taskSettings = this.formData.task_settings || {};
          const tvTemplates = [
            taskSettings.tv_save_path,
            taskSettings.anime_save_path,
            taskSettings.variety_save_path,
            taskSettings.documentary_save_path
          ].filter(Boolean);

          for (const template of tvTemplates) {
            const prefixParts = this.getStaticPrefixPartsFromTemplate(template);
            if (!prefixParts.length) continue;

            let matchesPrefix = true;
            for (let i = 0; i < prefixParts.length; i++) {
              if (pathParts[i] !== prefixParts[i]) {
                matchesPrefix = false;
                break;
              }
            }

            if (matchesPrefix) {
              protectionDepth = Math.max(protectionDepth, prefixParts.length);
            }
          }

          // 2) 保护包含电视识别关键词的目录（例如自定义关键词目录）
          const tvKeywords = this.getTVShowKeywords().filter(keyword => keyword && keyword.trim() !== '');
          if (tvKeywords.length > 0) {
            for (let i = 0; i < pathParts.length; i++) {
              const currentPart = pathParts[i] || '';
              const hitKeyword = tvKeywords.some(keyword => currentPart.includes(keyword));
              if (hitKeyword) {
                protectionDepth = Math.max(protectionDepth, i + 1);
              }
            }
          }

          return protectionDepth;
        },

        // 根据电视保存路径模板构建智能填充路径（仅替换前缀之后的部分）
        buildTvSavepathFromTemplate(currentSavepath, showName, seasonNumber, yearValue) {
          const tvSavePathTemplate = this.getTvSavePathTemplate();

          const templateParts = tvSavePathTemplate.split('/').map(part => (part || '').trim()).filter(part => part !== '');
          if (!templateParts.length) {
            return null;
          }

          const prefixParts = this.getStaticPrefixPartsFromTemplate(tvSavePathTemplate);
          const suffixParts = templateParts.slice(prefixParts.length);
          if (!suffixParts.length) {
            return null;
          }

          const currentParts = (currentSavepath || "").split('/');
          let baseProtectionDepth = this.getTvPathProtectionDepth(currentSavepath || "");
          if (prefixParts.length > 0) {
            const prefixMatched = prefixParts.every((part, idx) => currentParts[idx] === part);
            if (prefixMatched) {
              baseProtectionDepth = Math.max(baseProtectionDepth, prefixParts.length);
            }
          }

          while (currentParts.length < baseProtectionDepth) {
            currentParts.push('');
          }

          const baseParts = currentParts.slice(0, baseProtectionDepth);
          const fallbackVars = this.extractVariablesFromSavepathByTemplate(currentSavepath || "", tvSavePathTemplate);
          const resolvedShowName = (showName && String(showName).trim() !== "") ? showName : (fallbackVars.showName || "");
          const seasonValue = String(seasonNumber || '01').padStart(2, '0');
          const currentYear = String(yearValue || fallbackVars.year || new Date().getFullYear());

          const filledSuffixParts = suffixParts.map((part, idx) => {
            const existingSegment = currentParts[baseProtectionDepth + idx] || "";
            let nextPart = part;
            if (nextPart.includes('剧名') && !resolvedShowName) {
              // 硬保护：当剧名变量无法提取时，保留当前路径中已有目录名，避免被清空
              if (existingSegment) {
                return existingSegment;
              }
            }
            nextPart = nextPart.replace(/剧名/g, resolvedShowName);
            nextPart = nextPart.replace(/季数/g, seasonValue);
            nextPart = nextPart.replace(/年份/g, currentYear);
            return nextPart;
          });

          return [...baseParts, ...filledSuffixParts].join('/');
        },

        // 根据电视命名规则模板生成命名规则（任务名未包含季信息时使用）
        buildTvNamingFromRule(showName, seasonNumber, useSequenceNaming) {
          const ruleTemplate = this.getTvNamingRuleTemplate();
          const seasonValue = String(seasonNumber || '01').padStart(2, '0');

          let generatedRule = ruleTemplate
            .replace(/剧名/g, showName)
            .replace(/季数/g, seasonValue);

          if (useSequenceNaming) {
            generatedRule = generatedRule.replace(/\[\]/g, '{}');
          }

          return generatedRule;
        },

        changeTaskname(index, task) {
          if (this.smart_param.searchTimer) {
            clearTimeout(this.smart_param.searchTimer);
          }
          this.smart_param.searchTimer = setTimeout(() => {
            // 统一“编辑任务名称”场景：包含任务列表编辑、编辑任务弹窗、创建/添加任务时在名称输入框中的修改
            const isEditScenario = (index !== undefined && index !== null) || this.createTask.isEditMode;
            const autoSearchEnabledOnEdit =
              (this.formData.task_settings || {}).auto_search_resources_on_edit !== 'disabled';
            if (!isEditScenario || autoSearchEnabledOnEdit) {
              this.searchSuggestions(index, task.taskname, 0);
            }
          }, 1000);

          // 添加防抖机制，避免频繁的中间状态触发同步
          if (this.smart_param.syncTimer) {
            clearTimeout(this.smart_param.syncTimer);
          }
          this.smart_param.syncTimer = setTimeout(() => {
            this.performTasknameSync(index, task);
          }, 300); // 300ms 防抖延迟
        },

        performTasknameSync(index, task) {
          // 重新计算智能路径参数
          this.smart_param.index = index;
          this.smart_param.origin_savepath = task.savepath;
          const regex = new RegExp(`/${task.taskname.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(/|$)`);
          if (task.savepath && task.savepath.includes('TASKNAME')) {
            this.smart_param.savepath = task.savepath;
          } else if (task.savepath && task.savepath.match(regex)) {
            this.smart_param.savepath = task.savepath.replace(task.taskname, 'TASKNAME');
          } else {
            this.smart_param.savepath = undefined;
          }

          // 清理任务名称中的连续空格和特殊符号
          const cleanTaskName = task.taskname.replace(/\s+/g, ' ').trim();

          // 检测是否是不完整的季数格式（如 S0, S, - S 等），如果是则不处理
          const incompleteSeasonPattern = /[\s\.\-_]+S\d{0,1}$/i;
          if (incompleteSeasonPattern.test(cleanTaskName)) {
            return; // 不处理不完整的季数格式
          }
          
          // 提取任务名称中的分隔符格式
          // 使用与cleanTaskNameForSearch相同的季数格式匹配模式
          let showName, seasonNumber, nameSeparator = ' - '; // 默认分隔符
          let isTVShow = false; // 标记是否为电视节目
          let separatorMatch = null;
          
          // 匹配常见的季数格式
          const seasonPatterns = [
            /^(.*?)([\s\.\-_]+)S(\d+)$/i,  // 黑镜 - S07、折腰.S01、音你而来-S02
            /^(.*?)([\s\.\-_]+)Season\s*(\d+)$/i,  // 黑镜 - Season 1
            /^(.*?)(\s+)S(\d+)$/i,  // 快乐的大人 S02
            /^(.*?)([\s\.\-_]+)S(\d+)E\d+$/i,  // 处理 S01E01 格式
            /^(.*?)(\s+)第\s*(\d+)\s*季$/i,  // 处理 第N季 格式
            /^(.*?)([\s\.\-_]+)第\s*(\d+)\s*季$/i,  // 处理 - 第N季 格式
            /^(.*?)(\s+)第([一二三四五六七八九十零]+)季$/i,  // 处理 第一季、第二季 格式
            /^(.*?)([\s\.\-_]+)第([一二三四五六七八九十零]+)季$/i,  // 处理 - 第一季、- 第二季 格式
          ];
          
          // 尝试匹配各种格式
          for (const pattern of seasonPatterns) {
            const match = cleanTaskName.match(pattern);
            if (match) {
              separatorMatch = match;
              // 根据不同的格式，确定季序号的位置
              if (match[3] && match[3].match(/[一二三四五六七八九十百千万零两]/)) {
                // 将中文数字转换为阿拉伯数字
                const arabicNumber = chineseToArabic(match[3]);
                seasonNumber = arabicNumber !== null ? String(arabicNumber) : '01';
              } else {
                seasonNumber = match[3] || '01';
              }
              break;
            }
          }
          
          // 判断保存路径是否包含电视节目相关的关键词
          if (task.savepath) {
            const tvKeywords = this.getTVShowKeywords();
            isTVShow = tvKeywords.some(keyword => task.savepath.includes(keyword));
          }

          // 当任务名称包含季信息时，也按电视节目处理
          const hasSeason = separatorMatch !== null;
          if (hasSeason) {
            isTVShow = true;
          }
          
          if (separatorMatch) {
            // 提取剧名（去除末尾空格和特殊符号）
            showName = separatorMatch[1].trim().replace(/[\s\.\-_]+$/, '');
            // 季序号已在上面的循环中提取
            // 提取实际使用的分隔符
            const rawSeparator = separatorMatch[2];
            
            // 处理特殊情况：如果是"黑镜 - 第五季"这种格式，需要保留完整的" - "分隔符
            // 检查原始字符串中剧名后面的分隔符
            const fullSeparator = cleanTaskName.substring(showName.length, cleanTaskName.length - (separatorMatch[3] ? separatorMatch[3].length + 1 : 0)).match(/^([\s\.\-_]+)/);
            
            if (fullSeparator && fullSeparator[1]) {
              // 使用完整的分隔符
              nameSeparator = fullSeparator[1];
            } else {
              // 规范化分隔符（如果是连续的空格，转为单个空格）
              nameSeparator = rawSeparator.replace(/\s+/g, ' ');
              // 如果只有一个点号，保留点号
              if (rawSeparator === '.') {
                nameSeparator = '.';
              }
              // 如果是单个空格，保留单个空格
              else if (rawSeparator === ' ') {
                nameSeparator = ' ';
              }
            }
            // 其他情况保持原样
          } else {
            // 如果没有匹配到季序号格式，处理删除季数信息的情况
            showName = cleanTaskName;

            // 检查保存路径中是否已有季数信息，如果有且是电视节目类型，则保留原有季数
            let preserveExistingSeason = false;

            if (task.savepath && isTVShow) {
              // 统一季数解析：保持任务名/保存路径/命名规则三方同步
              const existingSeasonNum = this.resolveTaskSeasonNumber(task, '');

              // 只有当季数是有效的（不是00或空）时才保留
              if (existingSeasonNum && existingSeasonNum !== '00' && existingSeasonNum !== '0') {
                seasonNumber = existingSeasonNum;
                preserveExistingSeason = true;

                // 从保存路径中提取分隔符格式（仅在 Sxx 风格存在时同步分隔符）
                const pathParts = task.savepath.split('/');
                if (pathParts.length > 0) {
                  const lastPart = pathParts[pathParts.length - 1];
                  const separatorMatch = lastPart.match(/^(.*?)([\s\.\-_]+)S\d+/i);
                  if (separatorMatch) {
                    nameSeparator = separatorMatch[2];
                  }
                }
              }
            }

            // 如果没有保留现有季数，则使用默认值
            if (!preserveExistingSeason) {
              seasonNumber = '01';
            }
          }

          // 更新保存路径 - 无论是否使用智能路径，都确保倒数第二级目录更新
          if (task.savepath) {
            let hasAppliedTvTemplateSavepath = false;
            // 任务名不含季信息时，优先按用户配置的剧集保存路径模板（前缀后的部分）进行智能填充
            if (isTVShow && !hasSeason) {
              const generatedSavepath = this.buildTvSavepathFromTemplate(task.savepath, showName, seasonNumber);
              if (generatedSavepath) {
                task.savepath = generatedSavepath;
                hasAppliedTvTemplateSavepath = true;
              }
            }

            if (!hasAppliedTvTemplateSavepath) {
            // 分割保存路径为各级目录
            const pathParts = task.savepath.split('/');
            const protectionDepth = isTVShow ? this.getTvPathProtectionDepth(task.savepath) : 0;

            // 电视任务在保护层级之后至少保留两级可填充目录，不足时自动补齐
            if (isTVShow && protectionDepth > 0) {
              while (pathParts.length < protectionDepth + 2) {
                pathParts.push('');
              }
            }

            if (pathParts.length >= 2) {
              // 如果智能路径已设置，使用原有逻辑更新最后一级
              if (this.smart_param.savepath) {
                // 更新最后一级目录，但保留前面的路径结构
                let replacementName;
                if (isTVShow) {
                  // 电视节目格式：剧名 + 分隔符 + S季序号
                  replacementName = showName + nameSeparator + 'S' + seasonNumber.padStart(2, '0');
                } else {
                  // 非电视节目直接使用任务名称
                  replacementName = cleanTaskName;
                }
                const newPath = this.smart_param.savepath.replace('TASKNAME', replacementName);
                const newPathParts = newPath.split('/');
                pathParts[pathParts.length - 1] = newPathParts[newPathParts.length - 1];
              } else {
                // 根据是否为电视节目决定处理方式
                if (isTVShow) {
                  // 电视节目格式：剧名 + 分隔符 + S季序号
                  const newLastPart = showName + nameSeparator + 'S' + seasonNumber.padStart(2, '0');
                  pathParts[pathParts.length - 1] = newLastPart;
                } else {
                  // 非电视节目直接使用任务名称
                  pathParts[pathParts.length - 1] = cleanTaskName;
                }
              }
              
              // 处理倒数第二级目录（剧名+年份）- 无论是否使用智能路径，都更新
              if (pathParts.length >= 3) {
                const parentDir = pathParts[pathParts.length - 2];
                // 检查倒数第二级是否符合 "名称 (年份)" 格式
                const yearMatch = parentDir.match(/^(.+?)\s*[\(（](\d{4})[\)）]$/);

                if (yearMatch) {
                  if (isTVShow) {
                    // 电视节目：更新倒数第二级为新的剧名 + 年份
                    const year = yearMatch[2];
                    pathParts[pathParts.length - 2] = showName + ' (' + year + ')';
                  } else {
                    // 非电视节目：去除倒数第二级目录
                    pathParts.splice(pathParts.length - 2, 1);
                  }
                } else if (isTVShow) {
                  // 电视节目：当倒数第二级缺少年份时，自动补全为当年，保证最末两级都能智能填充
                  const currentYear = new Date().getFullYear();
                  pathParts[pathParts.length - 2] = showName + ' (' + currentYear + ')';
                }
              }

              // 更新保存路径
              task.savepath = pathParts.join('/');
            }
            }
          }
          
          // 额外处理：检查保存路径最末级是否包含中文季序号，如果包含则转换为标准格式
          if (task.savepath) {
            const pathParts = task.savepath.split('/');
            if (pathParts.length > 0) {
              const lastPart = pathParts[pathParts.length - 1];
              // 匹配中文季序号格式
              const chineseSeasonMatch = lastPart.match(/^(.*?)([\s\.\-_]+)第([一二三四五六七八九十百千万零两]+)季$/);
              if (chineseSeasonMatch) {
                const showName = chineseSeasonMatch[1].trim();
                const separator = chineseSeasonMatch[2];
                const chineseSeason = chineseSeasonMatch[3];
                
                // 将中文数字转换为阿拉伯数字
                const arabicNumber = chineseToArabic(chineseSeason);
                const seasonNumber = arabicNumber !== null ? String(arabicNumber) : '1';
                
                // 更新最末级目录为标准格式
                pathParts[pathParts.length - 1] = showName + separator + 'S' + seasonNumber.padStart(2, '0');
                task.savepath = pathParts.join('/');
              }
              
              // 匹配阿拉伯数字季序号格式
              const arabicSeasonMatch = lastPart.match(/^(.*?)([\s\.\-_]+)第(\d+)季$/);
              if (arabicSeasonMatch) {
                const showName = arabicSeasonMatch[1].trim();
                const separator = arabicSeasonMatch[2];
                const seasonNumber = arabicSeasonMatch[3];
                
                // 更新最末级目录为标准格式
                pathParts[pathParts.length - 1] = showName + separator + 'S' + seasonNumber.padStart(2, '0');
                task.savepath = pathParts.join('/');
              }
            }
          }
          
          // 更新命名规则 - 始终使用当前任务名称中的信息
          if (task.pattern) {
            // 根据是否为电视节目决定处理方式
            if (isTVShow) {
              // 任务名未包含季信息时，优先使用任务设置中的电视命名规则模板
              const shouldUseCustomRuleTemplate = !hasSeason;
              // 处理剧集命名模式
              if (task.use_episode_naming) {
                task.pattern = shouldUseCustomRuleTemplate
                  ? this.buildTvNamingFromRule(showName, seasonNumber, false)
                  : (showName + nameSeparator + 'S' + seasonNumber.padStart(2, '0') + 'E[]');
                task.episode_naming = task.pattern;
              } 
              // 处理顺序命名模式
              else if (task.use_sequence_naming) {
                task.pattern = shouldUseCustomRuleTemplate
                  ? this.buildTvNamingFromRule(showName, seasonNumber, true)
                  : (showName + nameSeparator + 'S' + seasonNumber.padStart(2, '0') + 'E{}');
                task.sequence_naming = task.pattern;
              }
            } else {
              // 非电视节目，仅在使用剧集或顺序命名时更新
              if (task.use_episode_naming) {
                // 如果原模式是纯E[]，直接使用任务名称
                if (task.pattern.trim() === 'E[]') {
                  task.pattern = cleanTaskName + 'E[]';
                } else if (task.pattern.includes('[]')) {
                  // 尝试保留原有格式，但更新剧名部分
                  const patternParts = task.pattern.split(/E\[\]/i);
                  if (patternParts.length > 0) {
                    task.pattern = cleanTaskName + 'E[]' + (patternParts[1] || '');
                  } else {
                    task.pattern = cleanTaskName + 'E[]';
                  }
                }
                task.episode_naming = task.pattern;
              } else if (task.use_sequence_naming) {
                // 同样处理顺序命名
                if (task.pattern.trim() === 'E{}' || task.pattern.trim() === '{}') {
                  task.pattern = cleanTaskName + 'E{}';
                } else if (task.pattern.includes('{}')) {
                  const patternParts = task.pattern.split(/E\{\}/i);
                  if (patternParts.length > 0) {
                    task.pattern = cleanTaskName + 'E{}' + (patternParts[1] || '');
                  } else {
                    task.pattern = cleanTaskName + 'E{}';
                  }
                }
                task.sequence_naming = task.pattern;
              }
            }
          }


        },
        // 从列表移除任务并保存；删除后重拍分享快照，避免索引错位导致 shareurl_subscribed_since 被误刷新
        finalizeTaskRemoval(index) {
          this.formData.tasklist.splice(index, 1);
          this.snapshotTaskShareResourceIds();
          this.saveConfig();
        },
        removeTask(index) {
          if (!confirm("确定要删除任务 [#" + (index + 1) + ": " + this.formData.tasklist[index].taskname + "] 吗？")) return;
          const task = this.formData.tasklist[index];
          const taskName = task.taskname || task.task_name;
          // 一次性任务（skip_calendar）不做日历清理，直接删除并保存
          if (task.skip_calendar === true) {
            this.finalizeTaskRemoval(index);
            return;
          }
          // 非一次性任务：先请求后端清理（含数据库与海报文件），再删除任务并保存配置
          axios.post('/api/calendar/purge_by_task', { task_name: taskName, save_path: task.savepath || task.save_path || '' })
            .then(() => {
              this.finalizeTaskRemoval(index);
            })
            .catch(() => {
              this.finalizeTaskRemoval(index);
            });
        },
        // ===== 任务列表多选模式（仅列表视图）：批量删除只保存一次配置 =====
        toggleTasklistSelectMode() {
          this.tasklist.selectMode = !this.tasklist.selectMode;
          if (!this.tasklist.selectMode) {
            this.tasklist.selectedTaskNames = [];
          } else if (this.tasklist.viewMode !== 'list') {
            // 多选仅支持列表视图，进入时自动切回
            this.tasklist.viewMode = 'list';
          }
        },
        isTaskSelected(task) {
          const name = task && (task.taskname || task.task_name);
          return !!name && this.tasklist.selectedTaskNames.includes(name);
        },
        toggleTaskSelection(task) {
          const name = task && (task.taskname || task.task_name);
          if (!name) return;
          if (this.tasklist.selectedTaskNames.includes(name)) {
            this.tasklist.selectedTaskNames = this.tasklist.selectedTaskNames.filter(n => n !== name);
          } else {
            this.tasklist.selectedTaskNames.push(name);
          }
        },
        // 全选当前筛选条件下可见的任务；已全部选中时取消全选
        selectAllVisibleTasks() {
          const visibleNames = this.tasklistVisibleTasks
            .map(task => task.taskname || task.task_name)
            .filter(Boolean);
          const allSelected = visibleNames.length > 0 && visibleNames.every(name => this.tasklist.selectedTaskNames.includes(name));
          if (allSelected) {
            const visibleSet = new Set(visibleNames);
            this.tasklist.selectedTaskNames = this.tasklist.selectedTaskNames.filter(n => !visibleSet.has(n));
          } else {
            this.tasklist.selectedTaskNames = Array.from(new Set(this.tasklist.selectedTaskNames.concat(visibleNames)));
          }
        },
        deleteSelectedTasks() {
          const names = Array.from(new Set(this.tasklist.selectedTaskNames));
          if (names.length === 0) return;
          const preview = names.slice(0, 5).join('、') + (names.length > 5 ? ` 等 ${names.length} 个任务` : '');
          if (!confirm(`确定要删除选中的 ${names.length} 个任务吗？\n${preview}`)) return;
          const targets = this.formData.tasklist.filter(t => names.includes(t.taskname || t.task_name));
          // 一次性任务（skip_calendar）不做日历清理；其余任务一次请求批量清理
          // 带上保存路径，后端可精确清理任务级数据（指标/快照/转存记录）
          const needPurge = targets.filter(t => t.skip_calendar !== true).map(t => ({
            task_name: t.taskname || t.task_name,
            save_path: t.savepath || t.save_path || ''
          }));
          const finalizeBatchRemoval = () => {
            // 整体过滤移除，避免逐个 splice 的索引错位；purge 失败不阻塞删除（与单删行为一致）
            this.formData.tasklist = this.formData.tasklist.filter(t => !names.includes(t.taskname || t.task_name));
            this.snapshotTaskShareResourceIds();
            this.tasklist.selectedTaskNames = [];
            this.tasklist.selectMode = false;
            this.saveConfig();
          };
          if (needPurge.length === 0) {
            finalizeBatchRemoval();
            return;
          }
          axios.post('/api/calendar/purge_by_tasks', { task_names: needPurge })
            .then(() => { finalizeBatchRemoval(); })
            .catch(() => { finalizeBatchRemoval(); });
        },
        // 本地日期时间 YYYY-MM-DD HH:MM:SS（用于订阅起始时间戳）
        formatLocalDateTime(date) {
          const dt = date instanceof Date ? date : new Date(date);
          const y = dt.getFullYear();
          const m = String(dt.getMonth() + 1).padStart(2, '0');
          const day = String(dt.getDate()).padStart(2, '0');
          const h = String(dt.getHours()).padStart(2, '0');
          const min = String(dt.getMinutes()).padStart(2, '0');
          const sec = String(dt.getSeconds()).padStart(2, '0');
          return `${y}-${m}-${day} ${h}:${min}:${sec}`;
        },
        // 规范订阅时间戳；仅日期则补 00:00:00
        normalizeShareSubscribedSince(sinceStr) {
          if (!sinceStr) return null;
          const s = String(sinceStr).trim();
          if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(s)) return s;
          if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return `${s} 00:00:00`;
          return s;
        },
        // 按自然日计算订阅天数（当日为第 1 天；忽略时分秒）
        getShareSubscriptionDays(sinceDateStr) {
          if (!sinceDateStr) return null;
          const datePart = String(sinceDateStr).trim().split(/\s+/)[0];
          const parts = datePart.split('-').map(Number);
          if (parts.length !== 3 || parts.some(n => Number.isNaN(n))) return null;
          const since = new Date(parts[0], parts[1] - 1, parts[2]);
          const now = new Date();
          const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
          const diff = Math.floor((today - since) / (24 * 60 * 60 * 1000));
          if (diff < 0) return null;
          return diff + 1;
        },
        snapshotTaskShareResourceIds() {
          const snap = {};
          (this.formData.tasklist || []).forEach((t, i) => {
            snap[i] = {
              share_resource_id: t.share_resource_id || this.getResourceIdFromUrl(t.shareurl) || null,
              shareurl_subscribed_since: t.shareurl_subscribed_since || null,
              share_author_name: t.share_author_name || null,
            };
          });
          this._taskShareSnapshot = snap;
        },
        buildPreviousTaskFromSnapshot(snap) {
          if (!snap) return null;
          return {
            share_resource_id: snap.share_resource_id || null,
            share_author_name: snap.share_author_name,
            shareurl_subscribed_since: snap.shareurl_subscribed_since,
          };
        },
        fetchShareAuthorMeta(shareurl) {
          const url = (shareurl || '').trim();
          if (!url) return Promise.resolve('');
          return axios.get('/get_share_author', { params: { shareurl: url } })
            .then(res => {
              if (res.data && res.data.success && res.data.data) {
                return (res.data.data.author_name || '').trim();
              }
              return '';
            })
            .catch(() => '');
        },
        async applyTaskShareMetadataOnSave(task, previousTask, authorNameHint) {
          if (!task || !task.shareurl) return;
          const newId = this.getResourceIdFromUrl(task.shareurl);
          if (!newId) return;

          let oldId = previousTask
            ? (previousTask.share_resource_id || this.getResourceIdFromUrl(previousTask.shareurl || ''))
            : null;
          const existingId = String(task.share_resource_id || '').trim() || null;
          // 任务自身资源 ID 与当前链接一致时视为未换链（防止删除任务后快照索引错位误判）
          if (existingId && existingId === newId) {
            oldId = existingId;
          }
          const nowTs = this.formatLocalDateTime(new Date());
          // 仅编辑保存时信任界面上的分享者提示；创建任务必须按当前链接重新拉取
          let hintName = '';
          if (previousTask && authorNameHint) {
            hintName = String(authorNameHint).trim();
            if (hintName === '未知' || hintName === '加载中') {
              hintName = '';
            }
          }

          if (oldId !== newId) {
            task.share_resource_id = newId;
            task.shareurl_subscribed_since = nowTs;
            let authorName = hintName;
            if (!authorName) {
              authorName = await this.fetchShareAuthorMeta(task.shareurl);
            }
            if (authorName) task.share_author_name = authorName;
          } else {
            if (!task.share_resource_id) task.share_resource_id = newId;
            if (!task.shareurl_subscribed_since) {
              task.shareurl_subscribed_since = nowTs;
            } else {
              const normalized = this.normalizeShareSubscribedSince(task.shareurl_subscribed_since);
              if (normalized && normalized !== task.shareurl_subscribed_since) {
                task.shareurl_subscribed_since = normalized;
              }
            }
            if (!task.share_author_name && task.shareurl) {
              const authorName = hintName || await this.fetchShareAuthorMeta(task.shareurl);
              if (authorName) task.share_author_name = authorName;
            }
          }
        },
        async prepareAllTasksShareMetadataForSave() {
          const tasks = this.formData.tasklist || [];
          for (let i = 0; i < tasks.length; i++) {
            const snap = this._taskShareSnapshot ? this._taskShareSnapshot[i] : null;
            await this.applyTaskShareMetadataOnSave(
              tasks[i],
              this.buildPreviousTaskFromSnapshot(snap),
              null
            );
          }
        },
        getSavedTaskForSuggestions() {
          if (!this.smart_param) return null;
          if (this.smart_param.index === -1 && this.createTask && this.createTask.isEditMode && this.createTask.editTaskIndex != null) {
            return (this.formData.tasklist && this.formData.tasklist[this.createTask.editTaskIndex]) || null;
          }
          if (this.smart_param.index >= 0 && this.formData.tasklist) {
            return this.formData.tasklist[this.smart_param.index] || null;
          }
          return null;
        },
        isSameSharerAsSavedTask(suggestion) {
          if (!suggestion) return false;
          const savedTask = this.getSavedTaskForSuggestions();
          if (!savedTask) return false;
          const savedId = savedTask.share_resource_id || this.getResourceIdFromUrl(savedTask.shareurl);
          const suggestionId = this.getResourceIdFromUrl(suggestion.shareurl);
          if (!savedId || !suggestionId || suggestionId === savedId) return false;

          const savedAuthorName = (savedTask.share_author_name || '').trim();
          const sugAuthorName = (suggestion.share_author_name || '').trim();
          return !!(savedAuthorName && sugAuthorName && savedAuthorName === sugAuthorName);
        },
        isSameSharerSuggestion(suggestion) {
          if (!suggestion || this.isCurrentSuggestion(suggestion)) return false;
          return this.isSameSharerAsSavedTask(suggestion);
        },
        // 解析系统配置中的资源搜索优选分享者列表（竖线分隔）
        getSearchPreferredSharers() {
          const raw = (this.formData.task_settings && this.formData.task_settings.search_preferred_sharers) || '';
          if (!String(raw).trim()) return [];
          return String(raw)
            .split('|')
            .map((name) => name.trim())
            .filter((name) => name.length > 0);
        },
        // 解析系统配置中的资源搜索屏蔽分享者列表（竖线分隔）
        getSearchBlockedSharers() {
          const raw = (this.formData.task_settings && this.formData.task_settings.search_blocked_sharers) || '';
          if (!String(raw).trim()) return [];
          return String(raw)
            .split('|')
            .map((name) => name.trim())
            .filter((name) => name.length > 0);
        },
        // 分享者昵称是否与屏蔽列表匹配（精确匹配，含夸克脱敏字符如 *）
        isBlockedSharerByName(authorName) {
          const blocked = this.getSearchBlockedSharers();
          if (!blocked.length) return false;
          const name = (authorName || '').trim();
          if (!name) return false;
          return blocked.includes(name);
        },
        isBlockedSharerSuggestion(suggestion) {
          if (!suggestion) return false;
          return this.isBlockedSharerByName(suggestion.share_author_name);
        },
        // 从搜索结果中移除屏蔽分享者的资源
        filterBlockedSharersFromResults(results) {
          if (!Array.isArray(results) || results.length === 0) return results || [];
          const blocked = this.getSearchBlockedSharers();
          if (!blocked.length) return results;
          return results.filter((item) => !this.isBlockedSharerSuggestion(item));
        },
        // 分享者昵称是否与优选列表匹配（精确匹配，含夸克脱敏字符如 *）
        isPreferredSharerSuggestion(suggestion) {
          if (!suggestion || this.isCurrentSuggestion(suggestion) || this.isSameSharerSuggestion(suggestion)) {
            return false;
          }
          const preferred = this.getSearchPreferredSharers();
          if (!preferred.length) return false;
          const authorName = (suggestion.share_author_name || '').trim();
          if (!authorName) return false;
          return preferred.includes(authorName);
        },
        getEditTaskSavedResourceId() {
          if (!this.createTask.isEditMode || this.createTask.editTaskIndex == null) return null;
          const saved = this.formData.tasklist && this.formData.tasklist[this.createTask.editTaskIndex];
          if (!saved) return null;
          return saved.share_resource_id || this.getResourceIdFromUrl(saved.shareurl);
        },
        isEditTaskPreviewingSavedResource() {
          const currentId = this.getResourceIdFromUrl(this.createTask.taskData.shareurl);
          const savedId = this.getEditTaskSavedResourceId();
          return !!(currentId && savedId && currentId === savedId);
        },
        getEditTaskSubscriptionDays() {
          if (!this.isEditTaskPreviewingSavedResource()) return null;
          const saved = this.formData.tasklist && this.formData.tasklist[this.createTask.editTaskIndex];
          if (!saved) return null;
          return this.getShareSubscriptionDays(saved.shareurl_subscribed_since);
        },
        // 已保存任务在配置中的分享者昵称（仅当预览资源 ID 与已保存一致时可用作回退）
        getEditTaskSavedShareAuthorName() {
          if (!this.createTask.isEditMode || this.createTask.editTaskIndex == null) return '';
          const saved = this.formData.tasklist && this.formData.tasklist[this.createTask.editTaskIndex];
          if (!saved) return '';
          const currentId = this.getResourceIdFromUrl(this.createTask.taskData.shareurl);
          const savedId = saved.share_resource_id || this.getResourceIdFromUrl(saved.shareurl);
          if (!currentId || !savedId || currentId !== savedId) return '';
          return (saved.share_author_name || '').trim();
        },
        resolveEditTaskShareAuthorDisplay(fetchedName) {
          const name = (fetchedName || '').trim();
          if (name && name !== '未知') return name;
          const fallback = this.getEditTaskSavedShareAuthorName();
          return fallback || name || '未知';
        },
        getEditTaskShareAuthorFooterText() {
          let author = (this.createTask.shareAuthor || '').trim();
          if (!author) {
            const fallback = this.getEditTaskSavedShareAuthorName();
            author = fallback || '加载中';
          } else if (author === '未知') {
            const fallback = this.getEditTaskSavedShareAuthorName();
            if (fallback) author = fallback;
          }
          const days = this.getEditTaskSubscriptionDays();
          if (days != null) {
            return `当前资源分享者：${author}，已订阅 ${days} 天`;
          }
          return `当前资源分享者：${author}`;
        },
        // 是否为任务列表页面的创建任务模式（非编辑、非影视发现）
        isTaskListCreateMode() {
          return !this.createTask.isEditMode && !this.createTask.movieData;
        },
        // 任务列表创建任务模态框左下角分享者文案（不含已订阅天数）
        getCreateTaskListShareAuthorFooterText() {
          let author = (this.createTask.shareAuthor || '').trim();
          if (!author) author = '加载中';
          return `当前资源分享者：${author}`;
        },
        // 任务列表：分享者与订阅天数悬停文案（读取配置 share_author_name / shareurl_subscribed_since）
        getTaskShareSubscriptionHoverText(task) {
          if (!task) return '';
          const author = (task.share_author_name || '').trim();
          const days = this.getShareSubscriptionDays(task.shareurl_subscribed_since);
          if (!author && days == null) return '';
          const authorDisplay = author || '未知';
          if (days != null) {
            return `资源分享者：${authorDisplay}，已订阅${days}天`;
          }
          return `资源分享者：${authorDisplay}`;
        },
        // 创建任务前清空分享者缓存，避免沿用上一条编辑任务留下的昵称
        resetCreateTaskShareAuthorState() {
          this.createTask.shareAuthor = '';
          this.editTaskShareAuthorResourceId = null;
          if (this.editTaskShareAuthorTimer) {
            clearTimeout(this.editTaskShareAuthorTimer);
            this.editTaskShareAuthorTimer = null;
          }
          this.editTaskShareAuthorReqId = (this.editTaskShareAuthorReqId || 0) + 1;
        },
        // 从分享详情或 token 响应中提取分享者昵称
        extractShareAuthorName(shareDetail) {
          if (!shareDetail) return '';
          if (shareDetail.author_name) {
            return String(shareDetail.author_name).trim();
          }
          const author = shareDetail.author;
          if (author && typeof author === 'object') {
            const name = author.nick_name || author.nickname || author.user_name || author.name || '';
            if (String(name).trim()) {
              return String(name).trim();
            }
          }
          return '';
        },
        // 编辑任务模态框：分享 ID 变化时刷新左下角分享者信息
        maybeRefreshEditTaskShareAuthor(shareurl) {
          if (!this.createTask.isEditMode) return;
          const url = (shareurl || '').trim();
          if (!url || !/pan\.(quark|qoark)\.cn\/s\//i.test(url)) {
            this.editTaskShareAuthorResourceId = null;
            this.createTask.shareAuthor = '';
            return;
          }
          const resourceId = this.getResourceIdFromUrl(url);
          if (!resourceId) return;
          if (resourceId === this.editTaskShareAuthorResourceId) return;
          this.refreshEditTaskShareAuthor(url, resourceId);
        },
        // 任务列表创建任务模态框：分享 ID 变化时刷新左下角分享者信息
        maybeRefreshTaskListCreateShareAuthor(shareurl) {
          if (!this.isTaskListCreateMode()) return;
          const url = (shareurl || '').trim();
          if (!url || !/pan\.(quark|qoark)\.cn\/s\//i.test(url)) {
            this.editTaskShareAuthorResourceId = null;
            this.createTask.shareAuthor = '';
            return;
          }
          const resourceId = this.getResourceIdFromUrl(url);
          if (!resourceId) return;
          if (resourceId === this.editTaskShareAuthorResourceId) return;
          this.refreshTaskListCreateShareAuthor(url, resourceId);
        },
        // 任务列表创建任务模态框：根据分享链接请求分享者昵称
        refreshTaskListCreateShareAuthor(shareurl, resourceId) {
          if (!this.isTaskListCreateMode()) return;
          const url = (shareurl || '').trim();
          if (!url || !/pan\.(quark|qoark)\.cn\/s\//i.test(url)) {
            this.editTaskShareAuthorResourceId = null;
            this.createTask.shareAuthor = '';
            return;
          }
          const pwdId = resourceId || this.getResourceIdFromUrl(url);
          const reqId = ++this.editTaskShareAuthorReqId;
          this.createTask.shareAuthor = '';
          axios.get('/get_share_author', { params: { shareurl: url } })
            .then(response => {
              if (reqId !== this.editTaskShareAuthorReqId) return;
              let fetchedName = '';
              if (response.data.success) {
                fetchedName = (response.data.data && response.data.data.author_name) || '';
              }
              this.createTask.shareAuthor = (fetchedName || '').trim() || '未知';
              if (pwdId) {
                this.editTaskShareAuthorResourceId = pwdId;
              }
            })
            .catch(() => {
              if (reqId !== this.editTaskShareAuthorReqId) return;
              this.createTask.shareAuthor = '未知';
            });
        },
        // 编辑任务模态框：根据分享链接请求分享者昵称
        refreshEditTaskShareAuthor(shareurl, resourceId) {
          if (!this.createTask.isEditMode) return;
          const url = (shareurl || '').trim();
          if (!url || !/pan\.(quark|qoark)\.cn\/s\//i.test(url)) {
            this.editTaskShareAuthorResourceId = null;
            this.createTask.shareAuthor = '';
            return;
          }
          const pwdId = resourceId || this.getResourceIdFromUrl(url);
          const reqId = ++this.editTaskShareAuthorReqId;
          // 请求期间保留配置中的昵称，避免失效链接先闪「未知」
          this.createTask.shareAuthor = this.getEditTaskSavedShareAuthorName() || '';
          axios.get('/get_share_author', { params: { shareurl: url } })
            .then(response => {
              if (reqId !== this.editTaskShareAuthorReqId) return;
              let fetchedName = '';
              if (response.data.success) {
                fetchedName = (response.data.data && response.data.data.author_name) || '';
              }
              this.createTask.shareAuthor = this.resolveEditTaskShareAuthorDisplay(fetchedName);
              if (pwdId) {
                this.editTaskShareAuthorResourceId = pwdId;
              }
            })
            .catch(() => {
              if (reqId !== this.editTaskShareAuthorReqId) return;
              this.createTask.shareAuthor = this.resolveEditTaskShareAuthorDisplay('');
            });
        },
        // 选择需转存的文件夹模态框：从搜索结果或任务配置获取分享者昵称（无需请求）
        getFileSelectShareAuthorFromSources() {
          const shareurl = (this.fileSelect.shareurl || '').trim();
          const resourceId = this.getResourceIdFromUrl(shareurl);
          if (!resourceId) return '';

          if (this.smart_param.taskSuggestions.data && this.smart_param.taskSuggestions.data.length > 0) {
            if (this.smart_param.currentResourceIndex >= 0 &&
                this.smart_param.currentResourceIndex < this.smart_param.taskSuggestions.data.length) {
              const current = this.smart_param.taskSuggestions.data[this.smart_param.currentResourceIndex];
              const currentId = this.getResourceIdFromUrl(current.shareurl);
              if (currentId === resourceId) {
                const name = (current.share_author_name || '').trim();
                if (name) return name;
              }
            }
            for (const item of this.smart_param.taskSuggestions.data) {
              const itemId = this.getResourceIdFromUrl(item.shareurl);
              if (itemId && itemId === resourceId) {
                const name = (item.share_author_name || '').trim();
                if (name) return name;
              }
            }
          }

          if (this.fileSelect.index !== null && this.fileSelect.index >= 0 && this.formData.tasklist[this.fileSelect.index]) {
            const task = this.formData.tasklist[this.fileSelect.index];
            const savedId = task.share_resource_id || this.getResourceIdFromUrl(task.shareurl);
            if (savedId && savedId === resourceId) {
              return (task.share_author_name || '').trim();
            }
          }

          return '';
        },
        resolveFileSelectShareAuthorDisplay(fetchedName) {
          const name = (fetchedName || '').trim();
          if (name && name !== '未知') return name;
          const fallback = this.getFileSelectShareAuthorFromSources();
          return fallback || name || '未知';
        },
        getFileSelectShareAuthorDisplay() {
          let author = (this.fileSelect.shareAuthor || '').trim();
          if (!author) {
            const fallback = this.getFileSelectShareAuthorFromSources();
            author = fallback || '加载中';
          } else if (author === '未知') {
            const fallback = this.getFileSelectShareAuthorFromSources();
            if (fallback) author = fallback;
          }
          return author;
        },
        refreshFileSelectShareAuthor(shareurl, resourceId) {
          if (!this.fileSelect.selectShare) return;
          const url = (shareurl || this.fileSelect.shareurl || '').trim();
          if (!url || !/pan\.(quark|qoark)\.cn\/s\//i.test(url)) {
            this.fileSelectShareAuthorResourceId = null;
            this.fileSelect.shareAuthor = '';
            return;
          }
          const pwdId = resourceId || this.getResourceIdFromUrl(url);
          const reqId = ++this.fileSelectShareAuthorReqId;
          this.fileSelect.shareAuthor = this.getFileSelectShareAuthorFromSources() || '';
          axios.get('/get_share_author', { params: { shareurl: url } })
            .then(response => {
              if (reqId !== this.fileSelectShareAuthorReqId) return;
              let fetchedName = '';
              if (response.data.success) {
                fetchedName = (response.data.data && response.data.data.author_name) || '';
              }
              this.fileSelect.shareAuthor = this.resolveFileSelectShareAuthorDisplay(fetchedName);
              if (pwdId) {
                this.fileSelectShareAuthorResourceId = pwdId;
              }
            })
            .catch(() => {
              if (reqId !== this.fileSelectShareAuthorReqId) return;
              this.fileSelect.shareAuthor = this.resolveFileSelectShareAuthorDisplay('');
            });
        },
        maybeRefreshFileSelectShareAuthor(shareurl) {
          if (!this.fileSelect.selectShare) return;
          const url = (shareurl || this.fileSelect.shareurl || '').trim();
          if (!url || !/pan\.(quark|qoark)\.cn\/s\//i.test(url)) {
            this.fileSelectShareAuthorResourceId = null;
            this.fileSelect.shareAuthor = '';
            return;
          }
          const resourceId = this.getResourceIdFromUrl(url);
          if (!resourceId) return;
          if (resourceId === this.fileSelectShareAuthorResourceId && this.fileSelect.shareAuthor) return;
          this.refreshFileSelectShareAuthor(url, resourceId);
        },
        onEditTaskShareurlInput() {
          clearTimeout(this.editTaskShareAuthorTimer);
          this.editTaskShareAuthorTimer = setTimeout(() => {
            if (this.createTask.isEditMode) {
              this.maybeRefreshEditTaskShareAuthor(this.createTask.taskData.shareurl);
            } else if (this.isTaskListCreateMode()) {
              this.maybeRefreshTaskListCreateShareAuthor(this.createTask.taskData.shareurl);
            }
          }, 500);
        },
        changeShareurl(task) {
          if (!task.shareurl) {
            if (this.createTask.isEditMode && task === this.createTask.taskData) {
              this.createTask.shareAuthor = '';
            } else if (this.isTaskListCreateMode() && task === this.createTask.taskData) {
              this.createTask.shareAuthor = '';
              this.editTaskShareAuthorResourceId = null;
            }
            return;
          }
          task["shareurl_ban"] = undefined;
          this.markTaskShareBanCleared(task);
          // 从URL中提取任务名
          try {
            const matches = decodeURIComponent(task.shareurl).match(/\/(\w{32})-([^\/]+)$/);
            if (matches) {
              task.taskname = task.taskname == "" ? matches[2] : task.taskname;
              task.savepath = task.savepath.replace(/TASKNAME/g, matches[2]);
            }
          } catch (e) {
            // 错误处理
          }
          // 从分享中提取任务名
          axios.get('/get_share_detail', { params: { shareurl: task.shareurl } })
            .then(response => {
              const share_detail = response.data.data
              if (!response.data.success) {
                if (share_detail.error.includes("提取码")) {
                  const passcode = prompt("检查失败[" + share_detail.error + "]，请输入提取码：");
                  if (passcode != null) {
                    task.shareurl = task.shareurl.replace(/pan.quark.cn\/s\/(\w+)(\?pwd=\w*)*/, `pan.quark.cn/s/$1?pwd=${passcode}`);
                    this.changeShareurl(task);
                    return;
                  }
                }

                // 检查是否是可恢复的网络错误或服务端临时错误
                if (share_detail.error && (
                    share_detail.error.includes("request error") ||
                    share_detail.error.includes("inner error") ||
                    share_detail.error.includes("网络错误") ||
                    share_detail.error.includes("服务端错误") ||
                    share_detail.error.includes("临时错误"))) {
                  // 忽略可恢复的错误，不设置 shareurl_ban
                  console.log('修改分享链接时出现可恢复错误，忽略此错误:', share_detail.error);
                  return;
                }

                // 使用格式化函数处理其他错误信息
                const formattedError = this.formatShareUrlBanMessage(share_detail.error);
                if (formattedError) {
                  task["shareurl_ban"] = formattedError;
                  this.markTaskShareBanActive(task, formattedError);
                }
              } else {
                // 检查文件列表是否为空
                if (share_detail.list !== undefined && share_detail.list.length === 0) {
                  task["shareurl_ban"] = "该分享已被删除，无法访问";
                  this.markTaskShareBanActive(task, task["shareurl_ban"]);
                } else {
                  task.taskname = task.taskname == "" ? share_detail.share.title : task.taskname;
                  task.savepath = task.savepath.replace(/TASKNAME/g, share_detail.share.title);
                  task["shareurl_ban"] = undefined;
                }
                if (this.createTask.isEditMode && task === this.createTask.taskData) {
                  const authorName = this.extractShareAuthorName(share_detail);
                  if (authorName) {
                    this.createTask.shareAuthor = authorName;
                    const resourceId = this.getResourceIdFromUrl(task.shareurl);
                    if (resourceId) {
                      this.editTaskShareAuthorResourceId = resourceId;
                    }
                  }
                } else if (this.isTaskListCreateMode() && task === this.createTask.taskData) {
                  const authorName = this.extractShareAuthorName(share_detail);
                  if (authorName) {
                    this.createTask.shareAuthor = authorName;
                    const resourceId = this.getResourceIdFromUrl(task.shareurl);
                    if (resourceId) {
                      this.editTaskShareAuthorResourceId = resourceId;
                    }
                  }
                }
              }
            })
            .catch(error => {
              // 网络请求失败，忽略错误，不设置 shareurl_ban
              console.log('修改分享链接时网络请求失败，忽略此错误:', error);
            });
        },
        // 运行日志：日志级别点击筛选
        filterByLogLevel(level, event) {
          // 防止事件冒泡
          if (event) {
            event.stopPropagation();
          }
          
          // 如果当前已经筛选了该级别，则取消筛选
          if (this.runtimeLogFilters.level === level) {
            this.runtimeLogFilters['level'] = '';
          } else {
            // 设置级别筛选值
            this.runtimeLogFilters['level'] = level;
          }
        },
        // 运行日志：统一获取日志原始文本
        getRuntimeLogText(log) {
          // 统一获取日志展示文本，避免空字符串被误判为无内容
          if (!log) {
            return '';
          }
          if (Object.prototype.hasOwnProperty.call(log, 'message')) {
            const message = log.message;
            if (message !== undefined && message !== null) {
              return String(message);
            }
          }
          return log.raw ? String(log.raw) : '';
        },
        // 运行日志：获取用于关键词匹配的小写文本
        // 增量合并复用行对象引用后可直接命中缓存，避免每 5 秒对数千行重复 toLowerCase；
        // 用「源文本引用」作为内容指纹，源文本一变（对象被替换或 message 更新）立即失效
        getRuntimeLogLowerText(log) {
          if (!log || typeof log !== 'object') {
            return '';
          }
          const source = this.getRuntimeLogText(log);
          const cached = _runtimeLogLowerTextCache.get(log);
          if (cached && cached.source === source) {
            return cached.lower;
          }
          const lower = source.toLowerCase();
          _runtimeLogLowerTextCache.set(log, { source: source, lower: lower });
          return lower;
        },
        // 运行日志：将日志文本转换为带可点击区域的 HTML
        getRuntimeLogDisplayHtml(log) {
          // 缓存：同一行对象内容不变时复用生成结果，避免长日志每次渲染重复转义
          if (!log || typeof log !== 'object') return '';
          const isMobile = typeof window !== 'undefined' && window.innerWidth <= 768;
          const hit = _runtimeLogHtmlCache.get(log);
          if (hit && hit.mobile === isMobile) return hit.html;
          const html = this._computeRuntimeLogDisplayHtml(log, isMobile);
          _runtimeLogHtmlCache.set(log, { mobile: isMobile, html });
          return html;
        },
        _computeRuntimeLogDisplayHtml(log, isMobile) {
          // 使用 v-html 时，先对原始文本进行转义，再插入自定义的可点击 span
          const text = this.getRuntimeLogText(log) || '';
          const escapeHtml = (str) => {
            return String(str)
              .replace(/&/g, '&amp;')
              .replace(/</g, '&lt;')
              .replace(/>/g, '&gt;')
              .replace(/"/g, '&quot;')
              .replace(/'/g, '&#39;');
          };
          const escapeAttr = (str) => {
            // 属性用的简单转义，避免引号破坏属性
            return String(str)
              .replace(/&/g, '&amp;')
              .replace(/"/g, '&quot;')
              .replace(/'/g, '&#39;')
              .replace(/</g, '&lt;')
              .replace(/>/g, '&gt;');
          };

          let html = escapeHtml(text);

          // 1. 任务名称: xxxx 中的 xxxx 可点击 —— 只处理首个“任务名称:”匹配，避免误伤其他内容
          html = html.replace(/(任务名称:\s*)(.+)/, (match, prefix, name) => {
            const trimmedName = name.trim();
            if (!trimmedName) return match;
            const safeName = escapeHtml(trimmedName);
            const safeAttr = escapeAttr(trimmedName);
            return `${prefix}<span class="runtime-log-taskname-clickable" data-taskname="${safeAttr}">${safeName}</span>`;
          });

          // 2. 将所有 >>> 替换为可点击的 span（在转义后的文本中是 &gt;&gt;&gt;）
          html = html.replace(/&gt;&gt;&gt;/g, '<span class="runtime-log-arrow-clickable" data-keyword="&gt;&gt;&gt;">&gt;&gt;&gt;</span>');

          // 3. 移动端与 filteredRuntimeLogs 一致为倒序（最新在上）；目录树 └ 角在视觉上像向上收口，
          //    换成 ┌（向下开口）更贴近从上往下阅读的「向下延续」感，且与桌面/文件 log 语义仍对应末枝
          if (isMobile) {
            html = html.split('└──').join('┌──');
          }

          return html;
        },
        // 运行日志：统一处理内容区域点击（事件委托，避免影响复制）
        handleRuntimeLogClick(log, event) {
          if (!event || !event.target) return;
          const target = event.target;

          // 点击 >>> 触发内容关键词快速筛选（再次点击则清空）
          if (target.classList && target.classList.contains('runtime-log-arrow-clickable')) {
            event.stopPropagation();
            this.toggleRuntimeLogKeywordFilter('>>>');
            return;
          }

          // 点击任务名称触发任务筛选（再次点击则清空）
          if (target.classList && target.classList.contains('runtime-log-taskname-clickable')) {
            event.stopPropagation();
            const taskName = (target.getAttribute('data-taskname') || target.textContent || '').trim();
            if (taskName) {
              this.toggleRuntimeLogTaskFilter(taskName);
            }
          }
        },
        // 运行日志：基于固定关键词（例如 >>>）的内容筛选开关
        toggleRuntimeLogKeywordFilter(keyword) {
          const current = (this.runtimeLogFilters.keyword || '').trim();
          if (current === keyword) {
            this.runtimeLogFilters['keyword'] = '';
          } else {
            this.runtimeLogFilters['keyword'] = keyword;
          }
        },
        // 运行日志：基于任务名称的任务筛选开关（与任务下拉保持一致）
        toggleRuntimeLogTaskFilter(taskName) {
          const current = (this.runtimeLogFilters.task || '').trim();
          if (current === taskName) {
            this.runtimeLogFilters['task'] = '';
          } else {
            this.runtimeLogFilters['task'] = taskName;
          }
        },
        parseTaskBlocks(logs) {
          // 解析日志中的任务块，返回任务块数组
          // 每个任务块包含：startIndex, endIndex, taskName, taskNumber
          const list = Array.isArray(logs) ? logs : [];
          // 缓存键 = 数组引用 + 长度：runtimeLogs 每次轮询都会被新数组替换（引用变化），
          // 同一数组内长度变化说明内容变了，两者合起来足以感知内容变化；
          // 命中时直接复用上次解析结果，避免每次筛选重扫全量日志
          const cached = _runtimeLogTaskBlocksCache.get(list);
          if (cached && cached.length === list.length) {
            return cached.blocks;
          }
          const blocks = [];
          let currentBlock = null;
          
          for (let i = 0; i < list.length; i++) {
            const log = list[i];
            const text = this.getRuntimeLogText(log);
            
            // 检查是否是任务块开始标记：格式为 #数字------------------
            const taskStartMatch = text.match(/^#(\d+)------------------/);
            if (taskStartMatch) {
              // 如果之前有未完成的任务块，先结束它（结束于上一个日志行）
              if (currentBlock && currentBlock.endIndex === -1) {
                currentBlock.endIndex = Math.max(i - 1, currentBlock.startIndex);
              }
              
              // 开始新的任务块
              const taskNumber = taskStartMatch[1];
              currentBlock = {
                startIndex: i,
                endIndex: -1, // 暂时设为-1，表示未结束
                taskName: '',
                taskNumber: taskNumber
              };
              blocks.push(currentBlock);
              continue;
            }
            
            // 如果当前在任务块中，检查是否是任务名称行
            if (currentBlock && currentBlock.taskName === '') {
              const taskNameMatch = text.match(/^任务名称:\s*(.+)$/);
              if (taskNameMatch) {
                currentBlock.taskName = taskNameMatch[1].trim();
              }
            }
            
            // 检查是否是任务块结束标记
            if (currentBlock && currentBlock.endIndex === -1) {
              // 检查是否是程序结束相关标记（这些标记表示任务块应该结束）
              // 任务块应该在推送通知之前结束，包括推送通知之前的空行
              if (text.includes('===============推送通知===============') ||
                  text.includes('===============程序结束===============')) {
                // 任务块结束于推送通知之前的最后一行（包括空行）
                // 如果上一行是空行，则包含它；否则结束于上一行
                currentBlock.endIndex = i - 1;
                currentBlock = null;
                continue;
              }
              
              // 检查是否是程序执行成功标记（这些标记不属于任务块）
              if (text.match(/^>>>\s+(定时运行全部任务|手动运行任务\s+\[.+\])\s+执行成功$/)) {
                // 执行成功标记不属于任务块，所以任务块结束于上一行
                currentBlock.endIndex = Math.max(i - 1, currentBlock.startIndex);
                currentBlock = null;
                continue;
              }
            }
          }
          
          // 处理最后一个未结束的任务块
          if (currentBlock && currentBlock.endIndex === -1) {
            currentBlock.endIndex = list.length - 1;
          }
          
          _runtimeLogTaskBlocksCache.set(list, { length: list.length, blocks: blocks });
          return blocks;
        },
        // 运行日志：按 id 增量合并（复用旧行对象引用）
        // 返回是否发生了实际变化；结构完全一致时跳过赋值，避免无意义重渲染
        _mergeRuntimeLogs(incoming) {
          const next = Array.isArray(incoming) ? incoming : [];
          const prev = Array.isArray(this.runtimeLogs) ? this.runtimeLogs : [];

          // 新列表与旧列表长度相同且逐项 id 一致 —— 内容没变，跳过赋值
          let sameStructure = prev.length === next.length;
          if (sameStructure) {
            for (let i = 0; i < next.length; i++) {
              const oldLog = prev[i];
              const newLog = next[i];
              if (!oldLog || !newLog || oldLog.id !== newLog.id) {
                sameStructure = false;
                break;
              }
            }
          }
          if (sameStructure) {
            return false;
          }

          // 按 id 复用旧行对象引用：getRuntimeLogDisplayHtml 用 WeakMap 按对象引用缓存 HTML，
          // 只有复用引用才能命中缓存，否则每 5 秒都要重新转义全部日志行
          const oldById = new Map();
          for (let i = 0; i < prev.length; i++) {
            const oldLog = prev[i];
            if (oldLog && oldLog.id !== undefined && oldLog.id !== null) {
              oldById.set(oldLog.id, oldLog);
            }
          }
          const merged = new Array(next.length);
          for (let i = 0; i < next.length; i++) {
            const newLog = next[i];
            const oldLog = (newLog && newLog.id !== undefined && newLog.id !== null)
              ? oldById.get(newLog.id)
              : undefined;
            merged[i] = oldLog || newLog;
          }
          this.runtimeLogs = merged;
          return true;
        },
        // 运行日志：当前是否停在「最新」一端
        // 桌面端最新在底部（越接近底部越新）；移动端倒序显示、最新在顶部
        _isRuntimeLogAtNewest(viewport) {
          const vp = viewport || this.$refs.runtimeLogViewport;
          if (!vp) return false;
          const isMobile = window.innerWidth <= 768;
          if (isMobile) {
            return vp.scrollTop <= 50;
          }
          const distanceFromBottom = vp.scrollHeight - vp.scrollTop - vp.clientHeight;
          return distanceFromBottom < 50;
        },
        // 运行日志：滚动到最新一行（贴底）
        //
        // 关键机制：content-visibility: auto 会让视口外的日志行跳过布局，
        // 于是 scrollHeight 严重低估（实测 3200 行低估近一半），
        // 单次 scrollTop = scrollHeight 会贴不到底、最后一行完全不可见。
        // 末尾 sentinel（.runlog-end）是**没有** content-visibility 的普通元素，
        // 强制布局它时，浏览器必须把前面所有 content-visibility 行的真实高度算出来，
        // scrollHeight 随即变得可信 —— 这才是贴底正确的真正原因。
        //
        // 因此这里刻意不使用 scrollIntoView：它会连带滚动所有可滚动祖先
        // （包括整个文档，实测把 window.scrollY 从 300 拽到 0），
        // 而用户正浏览页面中部时每 5 秒被拽回顶部是不可接受的。
        // 移动端为倒序列表（最新在上），对应把视口滚到顶部，不依赖高度测量。
        scrollRuntimeLogToNewest() {
          const viewport = this.$refs.runtimeLogViewport;
          if (!viewport) {
            return Promise.resolve();
          }
          const isMobile = window.innerWidth <= 768;
          // 单步调度：优先 rAF（与布局/绘制对齐），并带超时兜底 ——
          // 后台标签页或无合成器的环境里 rAF 可能被节流到数秒甚至不触发，
          // 而首次加载的「显示内容」正挂在这个 Promise 上，不能无限期等待
          const scheduleStep = (cb) => {
            let done = false;
            const run = () => {
              if (done) return;
              done = true;
              cb();
            };
            if (typeof requestAnimationFrame === 'function') {
              requestAnimationFrame(run);
            }
            setTimeout(run, 120);
          };
          // 把视口移到「最新」一端；返回是否已真正抵达最新端
          const jumpToNewest = () => {
            const vp = this.$refs.runtimeLogViewport;
            if (!vp) return true;
            if (isMobile) {
              // 倒序列表：最新在顶部，直接回到顶部（不依赖 scrollHeight 测量）
              vp.scrollTop = 0;
              return true;
            }
            // 先强制 sentinel 布局，把 content-visibility 行的真实高度逼出来
            const end = this.$refs.runtimeLogEnd;
            if (end) void end.offsetHeight;
            void vp.scrollHeight;
            vp.scrollTop = vp.scrollHeight;
            // 是否已贴到底（scrollTop 会被钳制在 scrollHeight - clientHeight）
            return vp.scrollHeight - vp.scrollTop - vp.clientHeight <= 1;
          };
          return new Promise((resolve) => {
            // 第一遍同步贴底（$nextTick 之后 DOM 已更新，此时贴底可避免可见的跳动）
            jumpToNewest();
            const writtenTop = viewport.scrollTop;
            // content-visibility 是「边滚边长」的：贴到底之后，新进入视口的行才做真实布局，
            // scrollHeight 会继续增长（实测贴底后还会再涨 109~218px），底部因此又远离一点。
            // 所以不能以「此刻是否已贴底」作为结束条件，而要连续若干次量测，
            // 直到「贴底 + scrollHeight 不再增长」同时成立才收敛。
            // 迭代次数有上限，避免异常情况下无限循环。
            // 两段节奏：
            //  - 前几轮用 rAF（快），尽快贴合；
            //  - 之后用递增延迟，因为 content-visibility 的真实高度是渲染后才异步补上的
            //    （实测贴底后 scrollHeight 还会再涨一次），必须等它落地再补一次贴底。
            const delays = [0, 0, 60, 160, 320, 600, 1000, 1600];
            let passIndex = 0;
            const pass = () => {
              const vp = this.$refs.runtimeLogViewport;
              if (vp !== viewport) {
                resolve();
                return;
              }
              // 期间用户主动滚离「最新」端就放弃，
              // 避免「用户刚翻看历史，被后台轮询拽回底部」
              if (isMobile) {
                if (vp.scrollTop > writtenTop + 8) {
                  resolve();
                  return;
                }
              } else if (vp.scrollTop < writtenTop - 8) {
                resolve();
                return;
              }
              const heightBefore = vp.scrollHeight;
              jumpToNewest();
              const heightAfter = vp.scrollHeight;
              passIndex++;
              if (passIndex >= delays.length) {
                resolve();
                return;
              }
              // 高度在变说明懒布局还在补，继续跟；高度稳定且已贴底也可以收工
              const stillGrowing = heightAfter !== heightBefore;
              if (!stillGrowing && vp.scrollHeight - vp.scrollTop - vp.clientHeight <= 1 && passIndex >= 3) {
                resolve();
                return;
              }
              const delay = delays[passIndex];
              if (delay > 0) {
                setTimeout(pass, delay);
              } else {
                scheduleStep(pass);
              }
            };
            scheduleStep(pass);
          });
        },
        fetchRuntimeLogs(force = false) {
          // in-flight 守卫：慢请求未返回时不再叠加新请求（5 秒轮询不会越积越多）
          if (this._runtimeLogFetching) {
            return Promise.resolve();
          }
          const hasLogs = Array.isArray(this.runtimeLogs) && this.runtimeLogs.length > 0;
          const shouldShowLoading = force || (!hasLogs && !this.runtimeLogLoading);
          const isInitialLoad = force && !hasLogs; // 判断是否是首次加载（强制刷新且没有现有日志）
          
          // 首次加载时先隐藏内容，避免闪现
          if (isInitialLoad) {
            this.runtimeLogInitialized = false;
          } else if (!this.runtimeLogInitialized && hasLogs) {
            // 如果不是首次加载但日志被隐藏了（比如从其他页面切换回来），立即显示
            this.runtimeLogInitialized = true;
          }
          
          if (shouldShowLoading) {
            this.runtimeLogLoading = true;
          }
          
          // 记录刷新前的滚动位置和内容高度
          const viewport = this.$refs.runtimeLogViewport;
          let previousScrollTop = 0;
          let previousScrollHeight = 0;
          let wasNearBottom = false;
          
          if (viewport) {
            previousScrollTop = viewport.scrollTop;
            previousScrollHeight = viewport.scrollHeight;
            // 判断用户是否停在「最新」一端：桌面端是接近底部（<50px），
            // 移动端列表倒序、最新在顶部，因此改为判断是否接近顶部
            wasNearBottom = this._isRuntimeLogAtNewest(viewport);
          }
          
          // 获取运行日志显示范围配置（天数），默认1天
          const displayDays = this.formData.performance && this.formData.performance.runtime_log_display_days 
            ? parseFloat(this.formData.performance.runtime_log_display_days) || 1 
            : 1;
          this._runtimeLogFetching = true;
          return axios.get('/api/runtime_logs', { params: { days: displayDays } })
            .then(res => {
              if (res.data && res.data.success) {
                // 增量合并而非整体替换：窗口滑动时存活行沿用旧对象引用，
                // 配合稳定的 :key 让 Vue 只 patch 变化的少量节点，不再全量重建 DOM
                const changed = this._mergeRuntimeLogs(res.data.logs || []);
                this.$nextTick(() => {
                  const vp = this.$refs.runtimeLogViewport;
                  if (!vp) {
                    // 视口还没渲染（不在运行日志页，或 DOM 尚未更新）：
                    // 这里**不能**设置 runtimeLogInitialized。内容此刻不可见，
                    // 若提前置位，下次进入运行日志页会看到「未滚动、停在顶部」的首屏。
                    // 保持隐藏，等真正渲染后由下一次 fetch 的贴底流程置位。
                    return;
                  }
                  // 重新判定一次：上一轮贴底后视口停在最新端，但本次合并让内容变长，
                  // 用刷新前的 wasNearBottom 会误判成「用户已离开」，于是不再跟随最新
                  const shouldFollow = isInitialLoad || wasNearBottom || this._isRuntimeLogAtNewest(vp);
                  if (shouldFollow) {
                    // 首次加载或用户停在最新端时贴底，保持自动跟随最新日志
                    this.scrollRuntimeLogToNewest().then(() => {
                      // 首次加载时，滚动完成后再显示内容，避免闪现「顶部 → 底部」
                      // 只有视口确实存在（上面已 return）才走到这里，因此不会出现
                      // 「未滚动就显示」的情况
                      if (isInitialLoad && this.$refs.runtimeLogViewport) {
                        this.runtimeLogInitialized = true;
                      }
                    });
                  } else if (changed) {
                    // 否则保持用户的滚动位置（按内容高度差补偿）
                    // 注意：content-visibility 下 scrollHeight 会低估，补偿量可能偏小，
                    // 但这里的方向是「不打断用户」，宁可略偏也不要强行贴底
                    const newScrollHeight = vp.scrollHeight;
                    const heightDiff = newScrollHeight - previousScrollHeight;
                    vp.scrollTop = Math.max(0, previousScrollTop + heightDiff);
                  }
                  // 确保如果不是首次加载，日志是显示的
                  if (!isInitialLoad && !this.runtimeLogInitialized) {
                    this.runtimeLogInitialized = true;
                  }
                });
              }
            })
            .catch(error => {
              console.error('获取运行日志失败:', error);
              // 出错时也要显示内容
              if (isInitialLoad) {
                this.runtimeLogInitialized = true;
              } else if (!this.runtimeLogInitialized) {
                this.runtimeLogInitialized = true;
              }
            })
            .finally(() => {
              this._runtimeLogFetching = false;
              if (shouldShowLoading) {
                this.runtimeLogLoading = false;
              }
            });
        },
        // 运行日志：启动/重启 5 秒轮询定时器（页面隐藏时不启动）
        _startRuntimeLogInterval() {
          if (this.runtimeLogPollingTimer) {
            return;
          }
          this.runtimeLogPollingTimer = setInterval(() => {
            this.fetchRuntimeLogs(false);
          }, 5000);
        },
        // 运行日志：仅清理定时器（页面隐藏时用，保留可见性监听器）
        _stopRuntimeLogInterval() {
          if (this.runtimeLogPollingTimer) {
            clearInterval(this.runtimeLogPollingTimer);
            this.runtimeLogPollingTimer = null;
          }
        },
        startRuntimeLogPolling() {
          // 已启动过（可见性监听器仍在）：只补定时器，不重复绑监听器
          if (this.runtimeLogVisibilityHandler) {
            this._startRuntimeLogInterval();
            this.fetchRuntimeLogs(false);
            return;
          }
          this.fetchRuntimeLogs(true);
          // 页面隐藏时不建定时器，等可见性回调里补
          if (!document.hidden) {
            this._startRuntimeLogInterval();
          }
          // 页面可见性守卫：隐藏时暂停 5 秒轮询，可见时立即补一次再恢复
          const onVisibilityChange = () => {
            if (document.hidden) {
              this._stopRuntimeLogInterval();
            } else {
              this.fetchRuntimeLogs(false);
              this._startRuntimeLogInterval();
            }
          };
          this.runtimeLogVisibilityHandler = onVisibilityChange;
          document.addEventListener('visibilitychange', onVisibilityChange);
        },
        stopRuntimeLogPolling() {
          this._stopRuntimeLogInterval();
          // 必须清理可见性监听器，否则离开页面后仍会触发轮询
          if (this.runtimeLogVisibilityHandler) {
            document.removeEventListener('visibilitychange', this.runtimeLogVisibilityHandler);
            this.runtimeLogVisibilityHandler = null;
          }
        },
        async runScriptNow(task_index = null) {
          // 单任务运行时若配置有未保存修改，先自动保存：
          // 「立即运行」发送的是表单实时数据（本次运行生效），但定时任务读取的是后端配置文件，
          // 若不保存，集数范围等新增字段不会持久化，定时任务将按旧配置执行（可能转存范围外的集）
          if (this.configModified) {
            if (task_index != null) {
              if (!await this.saveConfig()) return;
            } else if (!confirm('配置已修改但未保存，是否继续运行？')) {
              return;
            }
          }
          let body = {};
          if (task_index != null) {
            const task = taskForWrite(this.formData.tasklist[task_index]);
            delete task.runweek;
            delete task.enddate;
            body = {
              "tasklist": [task],
              "original_index": task_index + 1  // 添加原始索引，从1开始计数
            };
          }
          $('#logModal').modal('toggle');
          this.modalLoading = true;
          this.run_log = '';
          try {
            // 1. 发送 POST 请求
            const response = await fetch(`/run_script_now`, {
              method: 'POST',
              headers: {
                'Content-Type': 'application/json'
              },
              body: JSON.stringify(body)
            });
            if (!response.ok) {
              throw new Error(`HTTP error! Status: ${response.status}`);
            }
            // 2. 处理 SSE 流
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let partialData = '';
            while (true) {
              const { done, value } = await reader.read();
              if (done) {
                this.modalLoading = false;
                // 运行后刷新数据
                await this.refreshTransferDestinations();
                // 更新已转存数相关数据（后端已清除缓存，确保获取最新数据）
                try {
                  await this.loadTaskLatestInfo();
                  await this.loadTasklistMetadata();
                } catch (e) {
                  console.warn('更新已转存数数据失败:', e);
                }
                break;
              }
              partialData += decoder.decode(value);
              const lines = partialData.split('\n').filter(line => line.trim() !== '');
              for (const line of lines) {
                if (line.startsWith('data:')) {
                  const eventData = line.substring(5).trim();
                  if (eventData === '[DONE]') {
                    this.modalLoading = false;
                    await this.refreshTransferDestinations();
                    // 更新已转存数相关数据（后端已清除缓存，确保获取最新数据）
                    try {
                      await this.loadTaskLatestInfo();
                      await this.loadTasklistMetadata();
                    } catch (e) {
                      console.warn('更新已转存数数据失败:', e);
                    }
                    return;
                  }
                  // 日志级别标记着色（[ERROR]/[WARNING]/[SUCCESS]/[INFO]）
                  this.run_log += eventData
                    .replace(/\[(ERROR|CRITICAL|FATAL)\]/g, '<span class="log-error">[$1]</span>')
                    .replace(/\[(WARNING|WARN)\]/g, '<span class="log-warning">[$1]</span>')
                    .replace(/\[(SUCCESS|OK)\]/g, '<span class="log-success">[$1]</span>')
                    .replace(/\[(INFO|DEBUG|DEBUG2)\]/g, '<span class="log-info">[$1]</span>') + '\n';
                  // 在更新 run_log 后将滚动条滚动到底部
                  this.$nextTick(() => {
                    const modalBody = document.querySelector('.modal-body');
                    modalBody.scrollTop = modalBody.scrollHeight;
                  });
                }
              }
              partialData = '';
            }
          } catch (error) {
            this.modalLoading = false;
          }
        },
        getParentDirectory(path) {
          let parentDir = path.substring(0, path.lastIndexOf('/'))
          if (parentDir == "")
            parentDir = "/"
          return parentDir;
        },
        scrollToX(top = undefined) {
          if (top == undefined)
            top = document.documentElement.scrollHeight
          window.scrollTo({
            top: top,
            behavior: "smooth"
          });
        },
        getAvailablePlugins(plugins) {
          const availablePlugins = {};
          const pluginsFlagsArray = this.plugin_flags.split(',');
          for (const pluginName in plugins) {
            if (!pluginsFlagsArray.includes(`-${pluginName}`)) {
              availablePlugins[pluginName] = plugins[pluginName];
            }
          }
          return availablePlugins;
        },
        toggleAllWeekdays(task) {
          if (task.runweek.length === 7) {
            task.runweek = [];
          } else {
            task.runweek = [1, 2, 3, 4, 5, 6, 7];
          }
        },
        onExecutionModeChange() {
          // 批量更新所有任务的execution_mode
          if (this.formData.tasklist && this.formData.tasklist.length > 0) {
            this.formData.tasklist.forEach(task => {
              if (!task.hasOwnProperty('execution_mode')) {
                task['execution_mode'] = this.formData.execution_mode;
              } else {
                task.execution_mode = this.formData.execution_mode;
              }
            });
          }
        },
        searchSuggestions(index, taskname, deep = 1) {
          if (taskname.length < 2) {
            return;
          }
          // 兼容“直接点击资源搜索按钮”触发搜索的场景：
          // 即使用户未先聚焦任务名称输入框，也要写入同一套“任务聚焦上下文键”，
          // 以保证后续再次聚焦输入框时不会把刚才的搜索结果误判为“切换任务”而清空。
          let nextFocusContextKey = '';
          if (index === -1) {
            nextFocusContextKey = this.createTask.isEditMode
              ? `modal-edit-${this.createTask.editTaskIndex}`
              : 'modal-create';
          } else {
            nextFocusContextKey = `list-${index}`;
          }
          this.smart_param.focusContextKey = nextFocusContextKey;

          // 开始搜索前清除之前的搜索结果
          this.smart_param.taskSuggestions = {
            success: false,
            data: []
          };
          this.smart_param.isSearching = true;
          this.smart_param.validating = false; // 重置验证状态
          this.smart_param.index = index;
          // 确保显示下拉菜单
          this.smart_param.showSuggestions = true;
          try {
            // 启动新的搜索会话，后续增量结果仅在会话一致时才渲染
            const sessionId = ++this.smart_param.searchSessionId;
            axios.get('/task_suggestions', {
              params: {
                q: taskname,
                d: deep
              }
            }).then(response => {
              // 接收到数据后，过滤无效链接
              if (sessionId !== this.smart_param.searchSessionId) return; // 旧会话结果忽略
              if (response.data.success && response.data.data && response.data.data.length > 0) {
                // 使用新增的方法验证链接有效性
                this.validateSearchResults(response.data, sessionId);
              } else {
                this.smart_param.taskSuggestions = response.data;
                // 重新确认设置为true
                this.smart_param.showSuggestions = true;
                this.smart_param.isSearching = false;
                this.smart_param.validating = false; // 重置验证状态
              }
            }).catch(error => {
              this.smart_param.isSearching = false;
              this.smart_param.validating = false; // 重置验证状态
              
            });
          } catch (e) {
            this.smart_param.taskSuggestions = {
              error: "网络异常"
            };
            this.smart_param.isSearching = false;
            this.smart_param.validating = false; // 重置验证状态
            
          }
        },
        // 添加新方法来验证搜索结果
        validateSearchResults(searchData, sessionId) {
          // 如果没有搜索结果，直接返回
          if (!searchData.data || searchData.data.length === 0) {
            this.smart_param.taskSuggestions = searchData;
            this.smart_param.isSearching = false;
            this.smart_param.validating = false;
            return;
          }
          
          // 设置验证状态
          this.smart_param.validating = true;
          
          // 初始化验证进度
          this.smart_param.validateProgress = {
            total: searchData.data.length,
            current: 0,
            valid: 0
          };

          // 初始化一个结果数组和待处理数组
          const validResults = [];
          const toProcess = [...searchData.data]; // 复制数组，保留原始顺序
          
          // 批量处理的大小，每批次最多处理5个链接
          const batchSize = 5;
          
          // 解析时间用于排序（降序：最新在前）
          const getItemTs = (item) => this.parsePublishTs(item && item.publish_date, item && item.source, item && item.pansou_source);
          
          // 处理单个链接的函数
          const processLink = (link) => {
            return new Promise((resolve) => {
              if (!link.shareurl) {
                // 没有分享链接，直接跳过
                
                resolve(null);
                return;
              }
              
              // 使用现有的get_share_detail接口验证链接
              axios.get('/get_share_detail', { 
                params: { shareurl: link.shareurl }
              })
              .then(response => {
                // 更新进度
                this.smart_param.validateProgress.current++;
                if (sessionId !== this.smart_param.searchSessionId) {
                  resolve(null);
                  return;
                }
                
                if (response.data.success) {
                  // 检查文件列表是否为空
                  const shareDetail = response.data.data;
                  if (shareDetail.list && shareDetail.list.length > 0) {
                    // 过滤仅含空文件夹的分享（API share.file_only_num 为 0，无实际文件）
                    if (shareDetail.share_has_files === false) {
                      resolve(null);
                      return;
                    }
                    const enriched = { ...link };
                    enriched.share_author_name = this.extractShareAuthorName(shareDetail);
                    if (typeof shareDetail.share_total_size === 'number') {
                      enriched.share_total_size = shareDetail.share_total_size;
                    }
                    // 屏蔽分享者：匹配昵称的资源不进入结果列表
                    if (this.isBlockedSharerByName(enriched.share_author_name)) {
                      resolve(null);
                      return;
                    }
                    // 链接有效，添加到有效结果列表
                    this.smart_param.validateProgress.valid++;
                    resolve(enriched);
                    return;
                  }
                } else {
                  // 检查是否包含已知的失效原因（兼容原始 API 文案与格式化后的用户可见文案）
                  const error = (response.data && response.data.data && response.data.data.error)
                    ? String(response.data.data.error)
                    : ((response.data && response.data.message) ? String(response.data.message) : "");

                  // 非失效错误（含可恢复网络错误）则保留该结果
                  if (!this.isInvalidShareError(error)) {
                    const enriched = { ...link };
                    if (response.data.data) {
                      enriched.share_author_name = this.extractShareAuthorName(response.data.data);
                    }
                    if (this.isBlockedSharerByName(enriched.share_author_name)) {
                      resolve(null);
                      return;
                    }
                    this.smart_param.validateProgress.valid++;
                    resolve(enriched);
                    return;
                  }
                }
                
                // 链接无效
                
                resolve(null);
              })
              .catch(error => {
                // 验证出错，保守处理为有效
                this.smart_param.validateProgress.current++;
                this.smart_param.validateProgress.valid++;
                
                resolve({ ...link });
              });
            });
          };
          
          // 修改processBatch函数，增加快速显示功能
          const processBatch = async () => {
            // 新会话已开始或已被取消（validating=false）则停止当前批次
            if (sessionId !== this.smart_param.searchSessionId || !this.smart_param.validating) return;
            // 取下一批处理
            const batch = toProcess.splice(0, batchSize);
            if (batch.length === 0) {
              // 所有批次处理完毕
              this.finishValidation(searchData, validResults);
              return;
            }
            
            // 并行处理当前批次
            const results = await Promise.all(batch.map(processLink));
            
            // 收集有效结果
            results.forEach(result => {
              if (result) {
                validResults.push(result);
              }
            });
            
            // 动态排序（按发布时间/日期降序）
            validResults.sort((a, b) => getItemTs(b) - getItemTs(a));
            const visibleResults = this.filterBlockedSharersFromResults(validResults);
            
            // 每批次都增量更新到界面，显示当前有效数量并保持正在验证状态
            if (sessionId !== this.smart_param.searchSessionId || !this.smart_param.validating) return; // 渲染前再次检查会话
            this.smart_param.taskSuggestions = {
              success: searchData.success,
              source: searchData.source,
              data: [...visibleResults],
              message: `已找到${visibleResults.length}个有效链接，验证继续进行中...`
            };
            
            // 继续处理下一批
            processBatch();
          };
          
          // 开始批量处理前重置快速显示标记
          this.smart_param._hasShownInterimResults = false;
          // 清除上一次验证的超时定时器
          if (this.smart_param._validateTimeoutId) {
            clearTimeout(this.smart_param._validateTimeoutId);
            this.smart_param._validateTimeoutId = null;
          }
          processBatch();
          
          // 按结果数量动态计算超时：每条约 300ms，最少 60 秒，最多 10 分钟
          const totalCount = searchData.data.length;
          const validateTimeoutMs = Math.min(600000, Math.max(60000, totalCount * 300));
          this.smart_param._validateTimeoutId = setTimeout(() => {
            // 验证仍在进行中则提前结束，未检验的链接不纳入结果（避免失效资源被当作有效）
            if (this.smart_param.validating && sessionId === this.smart_param.searchSessionId) {
              this.smart_param.validating = false;
              this.smart_param.searchSessionId++;
              const skippedUnvalidated = toProcess.filter(item => item.shareurl).length;
              toProcess.length = 0;
              this.finishValidation(searchData, validResults, { skippedUnvalidated });
            }
          }, validateTimeoutMs);
        },
        // 完成验证并更新搜索结果
        finishValidation(searchData, validResults, extraOptions = {}) {
          // 清除验证超时定时器
          if (this.smart_param._validateTimeoutId) {
            clearTimeout(this.smart_param._validateTimeoutId);
            this.smart_param._validateTimeoutId = null;
          }
          // 清除快速显示标记
          this.smart_param._hasShownInterimResults = false;
          
          // 结束前做一次排序，确保最终顺序正确
          const getItemTs = (item) => this.parsePublishTs(item && item.publish_date, item && item.source, item && item.pansou_source);
          validResults.sort((a, b) => getItemTs(b) - getItemTs(a));
          const visibleResults = this.filterBlockedSharersFromResults(validResults);
          
          // 更新搜索结果
          let message = visibleResults.length === 0 ? "未找到有效的分享链接" : searchData.message;
          const skipped = extraOptions.skippedUnvalidated || 0;
          if (skipped > 0) {
            message = visibleResults.length > 0
              ? `验证超时，已省略 ${skipped} 个未检验链接（仅显示已验证的有效链接，共 ${visibleResults.length} 个）`
              : `验证超时，${skipped} 个链接未完成检验，未找到已验证的有效链接`;
          }
          const result = {
            success: searchData.success,
            source: searchData.source,
            data: visibleResults,
            message: message
          };
          
          
          this.smart_param.taskSuggestions = result;
          this.smart_param.isSearching = false;
          this.smart_param.validating = false;
          this.smart_param.showSuggestions = true;
        },
        selectSuggestion(index, suggestion) {
          // 不直接设置分享链接到输入框，只是打开文件选择模态框让用户浏览
          // 用户在模态框中导航后，最终的 this.fileSelect.shareurl 才是需要的地址
          if (!suggestion || !suggestion.shareurl) return;

          // 记录当前选择的资源索引，用于连续浏览功能
          const resourceIndex = this.smart_param.taskSuggestions.data.findIndex(item => 
            item.shareurl === suggestion.shareurl && 
            item.taskname === suggestion.taskname
          );
          this.smart_param.currentResourceIndex = resourceIndex;

          // 确保显示的是选择需转存的文件夹界面，而不是命名预览界面
          this.fileSelect.previewRegex = false;
          this.fileSelect.selectDir = true;
          this.showShareSelect(index, suggestion.shareurl);
        },
        // 导航到上一个资源
        navigateToPreviousResource() {
          if (this.smart_param.currentResourceIndex > 0) {
            this.smart_param.currentResourceIndex--;
            const previousResource = this.smart_param.taskSuggestions.data[this.smart_param.currentResourceIndex];
            if (previousResource) {
              // 在切换资源时，重置展示相关状态，避免错误提示残留
              this.fileSelect.error = undefined;
              this.fileSelect.fileList = [];
              this.fileSelect.paths = [];
              // 确保处于“选择需转存的文件夹”界面
              this.fileSelect.previewRegex = false;
              this.fileSelect.selectDir = true;
              // 如果基础链接变化，清空stoken强制刷新
              try {
                const oldBase = this.getShareurl(this.fileSelect.shareurl);
                const newBase = this.getShareurl(previousResource.shareurl);
                if (oldBase !== newBase) {
                  this.fileSelect.stoken = "";
                }
              } catch (e) {
                this.fileSelect.stoken = "";
              }
              // 更新当前分享链接并重新加载内容
              this.fileSelect.shareurl = previousResource.shareurl;
              this.fileSelectShareAuthorResourceId = null;
              this.fileSelect.shareAuthor = (previousResource.share_author_name || '').trim() || this.getFileSelectShareAuthorFromSources() || '';
              this.getShareDetail(0, 1);
            }
          }
        },
        // 导航到下一个资源
        navigateToNextResource() {
          if (this.smart_param.currentResourceIndex < this.smart_param.taskSuggestions.data.length - 1) {
            this.smart_param.currentResourceIndex++;
            const nextResource = this.smart_param.taskSuggestions.data[this.smart_param.currentResourceIndex];
            if (nextResource) {
              // 在切换资源时，重置展示相关状态，避免错误提示残留
              this.fileSelect.error = undefined;
              this.fileSelect.fileList = [];
              this.fileSelect.paths = [];
              // 确保处于“选择需转存的文件夹”界面
              this.fileSelect.previewRegex = false;
              this.fileSelect.selectDir = true;
              // 如果基础链接变化，清空stoken强制刷新
              try {
                const oldBase = this.getShareurl(this.fileSelect.shareurl);
                const newBase = this.getShareurl(nextResource.shareurl);
                if (oldBase !== newBase) {
                  this.fileSelect.stoken = "";
                }
              } catch (e) {
                this.fileSelect.stoken = "";
              }
              // 更新当前分享链接并重新加载内容
              this.fileSelect.shareurl = nextResource.shareurl;
              this.fileSelectShareAuthorResourceId = null;
              this.fileSelect.shareAuthor = (nextResource.share_author_name || '').trim() || this.getFileSelectShareAuthorFromSources() || '';
              this.getShareDetail(0, 1);
            }
          }
        },
        // 判断当前资源是否在搜索结果中
        isCurrentResourceInSearchResults() {
          if (!this.fileSelect.selectShare || !this.smart_param.taskSuggestions.data || this.smart_param.taskSuggestions.data.length === 0) {
            return false;
          }
          
          // 如果currentResourceIndex有效，说明用户是从搜索结果进入的（包括下级目录）
          if (this.smart_param.currentResourceIndex >= 0 && this.smart_param.currentResourceIndex < this.smart_param.taskSuggestions.data.length) {
            return true;
          }
          
          // 通过资源ID来判断当前资源是否在搜索结果中
          const currentResourceId = this.getResourceIdFromUrl(this.fileSelect.shareurl);
          if (!currentResourceId) {
            return false;
          }
          
          const isInResults = this.smart_param.taskSuggestions.data.some(resource => {
            const resourceId = this.getResourceIdFromUrl(resource.shareurl);
            return resourceId && resourceId === currentResourceId;
          });
          
          return isInResults;
        },
        // 判断某个搜索结果是否为当前资源（用于下拉框高亮）
        // 只以“分享链接”输入框中的链接为准，不跟随临时预览的资源
        isCurrentSuggestion(suggestion) {
          if (!suggestion || !this.smart_param) {
            return false;
          }

          let currentShareurl = null;

          // 创建任务场景（index 为 -1）：使用创建任务表单里的分享链接
          if (this.smart_param.index === -1 && this.createTask && this.createTask.taskData) {
            currentShareurl = this.createTask.taskData.shareurl;
          }
          // 编辑已有任务场景（index 为具体任务下标）：使用对应任务行里的分享链接
          else if (
            this.smart_param.index !== undefined &&
            this.smart_param.index !== null &&
            this.smart_param.index >= 0 &&
            this.formData &&
            this.formData.tasklist &&
            this.formData.tasklist[this.smart_param.index]
          ) {
            currentShareurl = this.formData.tasklist[this.smart_param.index].shareurl;
          }

          if (!currentShareurl) {
            return false;
          }

          // 使用资源ID判断，仅当资源ID一致时才高亮
          const currentResourceId = this.getResourceIdFromUrl(currentShareurl);
          if (!currentResourceId) {
            return false;
          }

          const suggestionId = this.getResourceIdFromUrl(suggestion.shareurl);
          return suggestionId && suggestionId === currentResourceId;
        },
        // 从分享链接中提取资源ID
        getResourceIdFromUrl(shareurl) {
          if (!shareurl) return null;
          
          try {
            // 夸克网盘分享链接格式：
            // https://pan.quark.cn/s/资源ID 或 https://pan.qoark.cn/s/资源ID
            // 支持 pan.quark.cn 和 pan.qoark.cn
            const match = shareurl.match(/pan\.(quark|qoark)\.cn\/s\/([a-zA-Z0-9]+)/);
            return match ? match[2] : null;
          } catch (e) {
            return null;
          }
        },
        addMagicRegex() {
          const newKey = `$MAGIC_${Object.keys(this.formData.magic_regex).length + 1}`;
          this.formData.magic_regex[newKey] = { pattern: '', replace: '' };
        },
        updateMagicRegexKey(oldKey, newKey) {
          if (oldKey !== newKey) {
            if (this.formData.magic_regex[newKey]) {
              alert(`魔法名 [${newKey}] 已存在，请使用其他名称`);
              return;
            }
            this.formData.magic_regex[newKey] = this.formData.magic_regex[oldKey];
            delete this.formData.magic_regex[oldKey];
          }
        },
        removeMagicRegex(key) {
          if (Object.keys(this.formData.magic_regex).length <= 1) return;
          if (confirm(`确定要删除魔法匹配规则 [${key}] 吗？`)) {
            delete this.formData.magic_regex[key];
          }
        },
        deleteFileForSelect(fid, fname, isDir, deleteRecords = false) {
          let confirmMessage = deleteRecords 
            ? `确定要删除此项目及其关联记录吗？` 
            : `确定要删除此项目吗？`;
            
          if (!confirm(confirmMessage)) {
            return;
          }
          
          // 获取当前路径作为save_path参数
          let save_path = "";
          if (this.fileSelect && this.fileSelect.paths) {
            save_path = this.fileSelect.paths.map(item => item.name).join("/");
          }
          
          axios.post('/delete_file', { fid: fid, file_name: fname, delete_records: deleteRecords, save_path: save_path })
            .then(response => {
              if (response.data.code === 0) {
                // 从列表中移除文件
                this.fileSelect.fileList = this.fileSelect.fileList.filter(item => item.fid !== fid);
                
                // 如果文件在选中列表中，也从选中列表中移除
                if (this.fileSelect.selectedFiles.includes(fid)) {
                  this.fileSelect.selectedFiles = this.fileSelect.selectedFiles.filter(id => id !== fid);
                  
                  // 如果选中列表为空，重置最后选择的索引
                  if (this.fileSelect.selectedFiles.length === 0) {
                    this.fileSelect.lastSelectedFileIndex = -1;
                  }
                }
                
                // 显示成功消息，根据是否删除记录显示不同的消息
                if (deleteRecords) {
                  const deletedRecords = response.data.deleted_records || 0;
                  this.showToast(`成功删除 1 个项目${deletedRecords > 0 ? `及其关联的 ${deletedRecords} 条记录` : ''}`);
                } else {
                  this.showToast('成功删除 1 个项目');
                }
                
                // 如果同时删除了记录，无论当前在哪个页面，都刷新历史记录
                if (deleteRecords) {
                  this.loadHistoryRecords();
                }
                // 仅当删除了记录时，才触发任务/日历刷新（统计依赖记录）
                if (deleteRecords && (response.data.deleted_records || 0) > 0) {
                  (async () => {
                    try {
                      const latestRes = await axios.get('/task_latest_info');
                      if (latestRes.data && latestRes.data.success) {
                        const latestFiles = latestRes.data.data.latest_files || {};
                        this.taskLatestFiles = latestFiles;
                        this.taskLatestRecords = latestRes.data.data.latest_records || {};
                        this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(latestFiles);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    try {
                      const tasksResponse = await axios.get('/api/calendar/tasks');
                      if (tasksResponse.data && tasksResponse.data.success) {
                        this.setCalendarTasks(tasksResponse.data.data.tasks);
                        this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                        const rawTypes = tasksResponse.data.data.content_types || [];
                        this.updateContentTypes(rawTypes);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    try {
                      await this.loadCalendarEpisodesLocal();
                      this.initializeCalendarDates();
                      await this.loadTodayUpdatesLocal();
                    } catch (e) {}
                  })();
                }
              } else {
                alert('删除失败: ' + response.data.message);
              }
            })
            .catch(error => {
              console.error('删除项目出错:', error);
              alert('删除项目出错: ' + (error.response?.data?.message || error.message));
            });
        },
        getSavepathDetail(params = 0, retryCount = 0, maxRetries = 1) {
          if (params === "" || params === null || params === undefined) {
            // 为空字符串时直接使用根目录fid
            params = 0;
          } else if (params.includes && params.includes('/')) {
            params = { path: params }
          } else {
            params = { fid: params }
          }
          this.modalLoading = true;

          // 根据模态框类型决定使用哪个账号
          // 任务配置相关的模态框始终使用主账号（索引0）
          // 文件整理页面的预览、移动、选择解压目标使用选中的账号
          const modalType = document.getElementById('fileSelectModal').getAttribute('data-modal-type');
          const accountIndex = (modalType === 'preview-filemanager' || modalType === 'move' || modalType === 'extract-target') ? this.fileManager.selectedAccountIndex : 0;

          // 添加账号索引参数
          if (typeof params === 'object' && params !== null) {
            params.account_index = accountIndex;
          } else {
            params = {
              fid: params,
              account_index: accountIndex
            };
          }
          axios.get('/get_savepath_detail', {
            params: params
          }).then(response => {
            this.fileSelect.fileList = response.data.data.list
            // 应用默认排序，但不改变当前的排序顺序
            this.manualSortFileList(this.fileSelect.sortBy, this.fileSelect.sortOrder);
            if (response.data.data.paths.length > 0) {
              this.fileSelect.paths = response.data.data.paths
            }
            this.modalLoading = false;
          }).catch(error => {
            // 增强版无感重试：添加缓存破坏参数，并仅在模态框仍打开时重试
            if (retryCount < maxRetries) {
              console.log(`获取文件夹列表失败，正在进行第 ${retryCount + 1} 次重试...`);
              setTimeout(() => {
                // 确保模态框仍处于打开状态，否则中止并结束loading
                const fileSelectModal = document.getElementById('fileSelectModal');
                if (!(fileSelectModal && fileSelectModal.classList.contains('show'))) {
                  this.modalLoading = false;
                  return;
                }
                // 为请求参数添加时间戳，避免潜在的缓存干扰
                if (typeof params === 'object' && params !== null) {
                  params._ts = Date.now();
                }
                this.getSavepathDetail(params, retryCount + 1, maxRetries);
              }, 600);
            } else {
              this.fileSelect.error = "获取文件夹列表失败，请关闭窗口再试一次";
              this.modalLoading = false;
            }
          });
        },
        showSavepathSelect(index) {
          this.fileSelect.selectShare = false;
          this.fileSelect.selectDir = true;
          this.fileSelect.previewRegex = false;
          this.fileSelect.error = undefined;
          this.fileSelect.fileList = [];
          this.fileSelect.paths = [];
          this.fileSelect.index = index;
          this.fileSelect.selectedFiles = [];
          this.fileSelect.lastSelectedFileIndex = -1;
          this.fileSelectTotalHover = false;
          // 重置排序状态为默认值 - 选择需转存的文件夹模态框默认修改时间倒序
          this.fileSelect.sortBy = "updated_at";
          this.fileSelect.sortOrder = "desc";

          // 设置模态框类型为target（保存目标文件夹）
          this.setFileSelectModalType('target');

          // 检查是否从创建任务模态框中打开，如果是则设置更高的z-index
          const createTaskModal = document.getElementById('createTaskModal');
          const fileSelectModal = document.getElementById('fileSelectModal');
          if (createTaskModal && createTaskModal.classList.contains('show')) {
            fileSelectModal.style.zIndex = '1060';
            // 查找并设置backdrop的z-index
            setTimeout(() => {
              const backdrop = document.querySelector('.modal-backdrop:last-child');
              if (backdrop) {
                backdrop.style.zIndex = '1055';
              }
            }, 50);
          } else {
            // 重置为默认值
            fileSelectModal.style.zIndex = '';
          }

          $('#fileSelectModal').modal('toggle');
          
          // 当savepath为空时，直接加载根目录
          // 处理创建任务模态框的情况（index为-1）
          const savepath = index === -1 ? this.createTask.taskData.savepath : this.formData.tasklist[index].savepath;
          if (!savepath || savepath === "") {
            this.getSavepathDetail(0); // 加载根目录
          } else {
            this.getSavepathDetail(savepath);
          }
        },
        getShareDetail(retryCount = 0, maxRetries = 1) {
          // 切换或重试前清理残留错误提示，避免覆盖新资源展示
          this.fileSelect.error = undefined;
          this.modalLoading = true;

          // 检查index是否有效，如果无效则使用默认值
          let regexConfig = {};
          if (this.fileSelect.index === -1) {
            // 创建任务模态框的情况
            const task = this.createTask.taskData;
            regexConfig = {
              pattern: task.pattern,
              replace: task.replace,
              taskname: task.taskname,
              filterwords: task.filterwords,
              keep_regex: task.keep_regex,
              magic_regex: this.formData.magic_regex,
              use_sequence_naming: task.use_sequence_naming,
              sequence_naming: task.sequence_naming,
              use_episode_naming: task.use_episode_naming,
              episode_naming: task.episode_naming,
              episode_patterns: this.formData.episode_patterns
            };
          } else if (this.fileSelect.index !== null && this.fileSelect.index >= 0 && this.formData.tasklist[this.fileSelect.index]) {
            const task = this.formData.tasklist[this.fileSelect.index];
            regexConfig = {
              pattern: task.pattern,
              replace: task.replace,
              taskname: task.taskname,
              filterwords: task.filterwords,
              keep_regex: task.keep_regex,
              magic_regex: this.formData.magic_regex,
              use_sequence_naming: task.use_sequence_naming,
              sequence_naming: task.sequence_naming,
              use_episode_naming: task.use_episode_naming,
              episode_naming: task.episode_naming,
              episode_patterns: this.formData.episode_patterns
            };
          } else {
            // 使用默认配置
            regexConfig = {
              pattern: '',
              replace: '',
              taskname: '',
              filterwords: '',
              keep_regex: '',
              magic_regex: this.formData.magic_regex,
              use_sequence_naming: false,
              sequence_naming: '',
              use_episode_naming: false,
              episode_naming: '',
              episode_patterns: this.formData.episode_patterns
            };
          }

          axios.post('/get_share_detail', {
            shareurl: this.fileSelect.shareurl,
            stoken: this.fileSelect.stoken,
            regex: regexConfig
          }).then(response => {
            if (response.data.success) {
              this.fileSelect.fileList = response.data.data.list;
              // 应用默认排序，但不改变当前的排序顺序
              this.manualSortFileList(this.fileSelect.sortBy, this.fileSelect.sortOrder);
              this.fileSelect.paths = response.data.data.paths;
              this.fileSelect.stoken = response.data.data.stoken;

              // 更新选择需转存的文件夹模态框左下角分享者信息
              if (this.fileSelect.selectShare) {
                const authorName = this.extractShareAuthorName(response.data.data);
                if (authorName) {
                  this.fileSelect.shareAuthor = this.resolveFileSelectShareAuthorDisplay(authorName);
                  const pwdId = this.getResourceIdFromUrl(this.fileSelect.shareurl);
                  if (pwdId) {
                    this.fileSelectShareAuthorResourceId = pwdId;
                  }
                } else {
                  this.maybeRefreshFileSelectShareAuthor();
                }
              }
              
              // 检查文件列表是否为空，仅在预览界面显示错误，不影响任务本身
              if (this.fileSelect.selectShare && (!this.fileSelect.fileList || this.fileSelect.fileList.length === 0)) {
                this.fileSelect.error = "该分享已被删除，无法访问";
                // 移除下面这段代码，避免在预览时直接设置任务的shareurl_ban
                // if (this.fileSelect.index !== null && this.formData.tasklist[this.fileSelect.index]) {
                //   this.$set(this.formData.tasklist[this.fileSelect.index], "shareurl_ban", "该分享已被删除，无法访问");
                // }
              }
              
              // 命名预览模式下，在数据加载完成后检查滚动条状态
              if (this.fileSelect.previewRegex) {
                this.$nextTick(() => {
                  this.checkPreviewScrollbar();
                });
              }
              // 成功加载后关闭加载状态
              this.modalLoading = false;
            } else {
              // 非法token等可恢复错误：执行一次无感自动重试
              const rawError = (response && response.data && response.data.data && response.data.data.error) ? response.data.data.error : '';
              const errorText = typeof rawError === 'string' ? rawError : String(rawError || '');
              const isIllegalToken = errorText.includes('非法token') || errorText.includes('Bad Parameter');
              const isRequestError = errorText.toLowerCase().includes('request error') ||
                                   errorText.toLowerCase().includes('inner error') ||
                                   errorText.toLowerCase().includes('网络错误') ||
                                   errorText.toLowerCase().includes('服务端错误') ||
                                   errorText.toLowerCase().includes('临时错误');
              if (isIllegalToken || isRequestError) {
                if (retryCount < maxRetries) {
                  console.log(`分享详情获取失败(${isIllegalToken ? '非法token' : 'request error'})，进行第 ${retryCount + 1} 次重试...`);
                  setTimeout(() => {
                    const fileSelectModal = document.getElementById('fileSelectModal');
                    if (!(fileSelectModal && fileSelectModal.classList.contains('show'))) {
                      this.modalLoading = false;
                      return;
                    }
                    // 清空stoken以强制刷新
                    this.fileSelect.stoken = "";
                    this.getShareDetail(retryCount + 1, maxRetries);
                  }, 600);
                  return; // 等待重试结果，不立刻结束loading
                }
                // 重试已用尽，给出统一提示
                this.fileSelect.error = "获取文件夹列表失败，请关闭窗口再试一次";
                this.modalLoading = false;
              } else {
                // 使用格式化函数处理不可恢复错误
                this.fileSelect.error = this.formatShareUrlBanMessage(rawError);
                this.modalLoading = false;
              }
            }
          }).catch(error => {
            // 增强版无感重试：清空 stoken 强制刷新令牌，并仅在模态框仍打开时重试
            if (retryCount < maxRetries) {
              console.log(`获取文件夹列表失败，正在进行第 ${retryCount + 1} 次重试...`);
              setTimeout(() => {
                const fileSelectModal = document.getElementById('fileSelectModal');
                if (!(fileSelectModal && fileSelectModal.classList.contains('show'))) {
                  this.modalLoading = false;
                  return;
                }
                // 清空stoken，促使后端重新获取有效的stoken
                this.fileSelect.stoken = "";
                this.getShareDetail(retryCount + 1, maxRetries);
              }, 600);
            } else {
              this.fileSelect.error = "获取文件夹列表失败，请关闭窗口再试一次";
              this.modalLoading = false;
            }
          });
        },
        showShareSelect(index, shareurl = null) {
          this.fileSelect.selectShare = true;
          this.fileSelect.fileList = [];
          this.fileSelect.paths = [];
          this.fileSelect.error = undefined;
          // 根据模式设置不同的默认排序
          if (this.fileSelect.previewRegex) {
            // 命名预览模式下使用重命名列倒序排序
            this.fileSelect.sortBy = "file_name_re";
            this.fileSelect.sortOrder = "desc";
          } else if (this.fileSelect.selectDir) {
            // 选择需转存的文件夹模态框：默认修改时间倒序
            this.fileSelect.sortBy = "updated_at";
            this.fileSelect.sortOrder = "desc";
          } else {
            // 选择起始文件模态框：使用文件名倒序排序（使用全局文件排序函数）
            this.fileSelect.sortBy = "file_name";
            this.fileSelect.sortOrder = "desc";
          }
          // 处理创建任务模态框的情况（index为-1）
          const currentShareurl = index === -1 ? this.createTask.taskData.shareurl : this.formData.tasklist[index].shareurl;
          if (this.getShareurl(this.fileSelect.shareurl || '') != this.getShareurl(currentShareurl || '')) {
            this.fileSelect.stoken = "";
          }
          this.fileSelect.shareurl = shareurl || currentShareurl;
          this.fileSelect.index = index;
          
          // 检查当前分享链接是否在搜索结果中，如果在则设置正确的索引
          const finalShareurl = shareurl || currentShareurl;
          if (this.smart_param.taskSuggestions.data && this.smart_param.taskSuggestions.data.length > 0) {
            const currentResourceId = this.getResourceIdFromUrl(finalShareurl);
            let resourceIndex = -1;
            
            if (currentResourceId) {
              resourceIndex = this.smart_param.taskSuggestions.data.findIndex(item => {
                const itemResourceId = this.getResourceIdFromUrl(item.shareurl);
                return itemResourceId && itemResourceId === currentResourceId;
              });
            }
            
            this.smart_param.currentResourceIndex = resourceIndex;
          } else {
            // 如果没有搜索结果，重置currentResourceIndex
            this.smart_param.currentResourceIndex = -1;
          }

          // 选择需转存的文件夹：切换资源时重置分享者缓存，并先用本地来源预填
          if (this.fileSelect.selectShare) {
            const openingResourceId = this.getResourceIdFromUrl(this.fileSelect.shareurl);
            if (openingResourceId !== this.fileSelectShareAuthorResourceId) {
              this.fileSelectShareAuthorResourceId = null;
            }
            this.fileSelect.shareAuthor = this.getFileSelectShareAuthorFromSources() || '';
          }
          
          // 根据不同条件设置模态框类型
          if (this.fileSelect.previewRegex) {
            this.setFileSelectModalType('preview');
          } else if (this.fileSelect.selectDir) {
            this.setFileSelectModalType('source');
          } else {
            this.setFileSelectModalType('start-file');
          }

          // 检查是否从创建任务模态框中打开，如果是则设置更高的z-index
          const createTaskModal = document.getElementById('createTaskModal');
          const fileSelectModal = document.getElementById('fileSelectModal');
          if (createTaskModal && createTaskModal.classList.contains('show')) {
            fileSelectModal.style.zIndex = '1060';
            // 查找并设置backdrop的z-index
            setTimeout(() => {
              const backdrop = document.querySelector('.modal-backdrop:last-child');
              if (backdrop) {
                backdrop.style.zIndex = '1055';
              }
            }, 50);
          } else {
            // 重置为默认值
            fileSelectModal.style.zIndex = '';
          }

          $('#fileSelectModal').modal('show');
          // 调用getShareDetail时不传递任何参数，使用默认的重试机制
          this.getShareDetail(0, 1);
          
          // 命名预览模式下，确保在模态框显示后检查滚动条状态
          if (this.fileSelect.previewRegex) {
            this.$nextTick(() => {
              this.checkPreviewScrollbar();
            });
          }
        },
        navigateTo(fid, name) {
          // 新增：命名预览模式下（文件整理页面），切换目录时刷新预览
          if (this.fileSelect.previewRegex && this.fileSelect.index === -1) {
            // 仅更新预览目录，不影响文件整理页当前目录
            // 更新面包屑路径
            if (fid == "0") {
              this.fileSelect.paths = [];
            } else {
              const index = this.fileSelect.paths.findIndex(item => item.fid === fid);
              if (index !== -1) {
                this.fileSelect.paths = this.fileSelect.paths.slice(0, index + 1);
              } else {
                this.fileSelect.paths.push({ fid: fid, name: name });
              }
            }
            // 进入子目录后处理该目录下的全部项目
            this.fileSelect.renameScopeFileIds = null;
            // 直接刷新命名预览（不关闭模态框）
            this.showFileManagerNamingPreview(fid);
            return;
          }
          const path = { fid: fid, name: name }
          if (this.fileSelect.selectShare) {
            this.fileSelect.shareurl = this.getShareurl(this.fileSelect.shareurl, path);
            // 使用重试机制调用getShareDetail
            this.getShareDetail(0, 1);
          } else {
            if (this.isSavepathSelectModal()) {
              this.fileSelect.selectedFiles = [];
              this.fileSelect.lastSelectedFileIndex = -1;
            }
            if (fid == "0") {
              this.fileSelect.paths = []
            } else {
              const index = this.fileSelect.paths.findIndex(item => item.fid === fid);
              if (index !== -1) {
                this.fileSelect.paths = this.fileSelect.paths.slice(0, index + 1)
              } else {
                this.fileSelect.paths.push({ fid: fid, name: name })
              }
            }
            // 使用重试机制调用getSavepathDetail
            this.getSavepathDetail(fid, 0, 1);
          }
        },
        selectCurrentFolder(addTaskname = false) {
          if (this.fileManager.extract.selectExtractFolderMode) {
            // 解压目标文件夹选择模式
            const targetFolderId = this.fileSelect.paths.length > 0
              ? this.fileSelect.paths[this.fileSelect.paths.length - 1].fid
              : "0";
            const targetFolderPath = this.fileSelect.paths.length > 0
              ? this.fileSelect.paths.map(p => p.name).join('/')
              : '根目录';
            
            // 保存选择的解压目标文件夹
            this.fileManager.extract.targetFolderId = targetFolderId;
            this.fileManager.extract.targetFolderPath = targetFolderPath;
            
            // 关闭文件选择模态框
            $('#fileSelectModal').modal('hide');
            
            // 重置选择解压目标文件夹模式
            this.fileManager.extract.selectExtractFolderMode = false;
          } else if (this.fileSelect.moveMode) {
            // 移动文件模式
            this.moveFilesToCurrentFolder();
          } else if (this.fileSelect.selectShare) {
            // 检查index是否有效
            if (this.fileSelect.index === -1) {
              // 创建任务模态框的情况
              this.createTask.taskData.shareurl_ban = undefined;
              // 如果是分享文件夹且文件列表为空，则设置shareurl_ban
              if (!this.fileSelect.fileList || this.fileSelect.fileList.length === 0) {
                this.createTask.taskData["shareurl_ban"] = "该分享已被删除，无法访问";
              }
              // 只有在用户点击"转存当前文件夹"时才更新分享链接
              // 使用用户最终访问的分享链接地址（包含用户导航后的路径）
              this.createTask.taskData.shareurl = this.fileSelect.shareurl;
              if (this.createTask.isEditMode) {
                this.maybeRefreshEditTaskShareAuthor(this.createTask.taskData.shareurl);
              } else if (this.isTaskListCreateMode()) {
                this.maybeRefreshTaskListCreateShareAuthor(this.createTask.taskData.shareurl);
              }
            } else if (this.fileSelect.index !== null && this.fileSelect.index >= 0 && this.formData.tasklist[this.fileSelect.index]) {
              this.formData.tasklist[this.fileSelect.index].shareurl_ban = undefined;
              // 如果是分享文件夹且文件列表为空，则设置shareurl_ban
              if (!this.fileSelect.fileList || this.fileSelect.fileList.length === 0) {
                this.formData.tasklist[this.fileSelect.index]["shareurl_ban"] = "该分享已被删除，无法访问";
              }
              // 只有在用户点击"转存当前文件夹"时才更新分享链接
              // 使用用户最终访问的分享链接地址（包含用户导航后的路径）
              this.formData.tasklist[this.fileSelect.index].shareurl = this.fileSelect.shareurl;
            }
          } else {
            // 检查index是否有效
            if (this.fileSelect.index === -1) {
              // 创建任务模态框的情况
              this.createTask.taskData.savepath = this.fileSelect.paths.map(item => item.name).join("/");
              if (addTaskname) {
                // 使用自定义文件夹路径
                const customFolderPath = this.generateCustomFolderPath(this.createTask.taskData);
                this.createTask.taskData.savepath += "/" + customFolderPath;
              }
            } else if (this.fileSelect.index !== null && this.fileSelect.index >= 0 && this.formData.tasklist[this.fileSelect.index]) {
              // 去掉前导斜杠，避免双斜杠问题
              this.formData.tasklist[this.fileSelect.index].savepath = this.fileSelect.paths.map(item => item.name).join("/");
              if (addTaskname) {
                this.formData.tasklist[this.fileSelect.index].savepath += "/" + this.formData.tasklist[this.fileSelect.index].taskname
              }
            }
          }
          if (!this.fileSelect.moveMode) {
            $('#fileSelectModal').modal('hide')
            // 用户已确认选择，自动关闭搜索结果下拉菜单
            this.smart_param.showSuggestions = false;
          }
        },
        // 移动文件或文件夹到当前文件夹（navigateToTarget 为 true 时移动后导航到目标文件夹）
        moveFilesToCurrentFolder(navigateToTarget = false) {
          if (!this.fileSelect.moveFileIds || this.fileSelect.moveFileIds.length === 0) {
            alert('没有选择要移动的项目');
            return;
          }

          // 获取目标文件夹ID
          const targetFolderId = this.fileSelect.paths.length > 0
            ? this.fileSelect.paths[this.fileSelect.paths.length - 1].fid
            : "0";

          // 记录源目录ID（文件原本所在的目录）
          const sourceFolderId = this.fileManager.currentFolder || "0";

          const fileCount = this.fileSelect.moveFileIds.length;
          const confirmMessage = fileCount === 1
            ? '确定要移动此项目吗？'
            : `确定要移动选中的 ${fileCount} 个项目吗？`;

          if (!confirm(confirmMessage)) {
            return;
          }

          // 文件夹不能移动到自身或其子目录内
          for (const fid of this.fileSelect.moveFileIds) {
            const itemInfo = this.getFileManagerItemInfo(fid);
            if (!itemInfo.dir) {
              continue;
            }
            if (fid === targetFolderId) {
              alert('不能将文件夹移动到自身');
              return;
            }
            if (this.fileSelect.paths.some(pathItem => pathItem.fid === fid)) {
              alert('不能将文件夹移动到其自身内部');
              return;
            }
          }

          // 调用移动 API
          axios.post('/move_file', {
            file_ids: this.fileSelect.moveFileIds,
            target_folder_id: targetFolderId,
            account_index: this.fileManager.selectedAccountIndex
          })
          .then(response => {
            if (response.data.success) {
              this.showToast(`成功移动 ${response.data.moved_count} 个项目`);

              // 关闭模态框
              $('#fileSelectModal').modal('hide');

              // 重置移动模式相关参数
              this.fileSelect.moveMode = false;
              this.fileSelect.moveFileIds = [];
              this.fileSelect.index = null; // 重置index避免后续访问undefined

              // 清空选中的项目
              this.clearFileManagerSelection();

              // 延迟刷新以确保后端处理完成
              setTimeout(() => {
                if (navigateToTarget) {
                  const navId = targetFolderId === '0' ? 'root' : targetFolderId;
                  const targetFolderName = this.fileSelect.paths.length > 0
                    ? this.fileSelect.paths[this.fileSelect.paths.length - 1].name
                    : '';
                  this.navigateToFolder(navId, targetFolderName);
                }

                // 刷新当前页面显示（未导航时为源目录，导航后为目标目录）
                this.refreshCurrentFolderCache();

                if (navigateToTarget) {
                  // 前往目标文件夹后，额外刷新源目录缓存
                  const normalizedSourceId = sourceFolderId === '0' ? 'root' : sourceFolderId;
                  const normalizedTargetId = targetFolderId === '0' ? 'root' : targetFolderId;
                  if (normalizedSourceId !== normalizedTargetId) {
                    this.refreshFolderCache(normalizedSourceId);
                  }
                } else if (targetFolderId !== sourceFolderId) {
                  this.refreshFolderCache(targetFolderId);
                }

                // 刷新源目录的上级目录（更新源文件夹的项目数量）
                const sourceParentFolderId = this.getParentFolderId(sourceFolderId);
                if (sourceParentFolderId !== null) {
                  this.refreshFolderCache(sourceParentFolderId);
                }

                // 刷新目标目录的上级目录（更新目标文件夹的项目数量）
                if (targetFolderId !== sourceFolderId) {
                  const targetParentFolderId = this.getParentFolderId(targetFolderId);
                  if (targetParentFolderId !== null && targetParentFolderId !== sourceParentFolderId) {
                    this.refreshFolderCache(targetParentFolderId);
                  }
                }
              }, 500); // 延迟500ms确保后端处理完成
            } else {
              const errorMessage = response.data.message || '移动失败';
              // 对于"不能移动至相同目录"错误使用Toast通知
              if (errorMessage.includes('不能移动至相同目录')) {
                this.showToast('不能移动至相同目录');
              } else {
                this.showToast(errorMessage);
              }
            }
          })
          .catch(error => {
            console.error('移动文件失败:', error);
            this.showToast('移动文件失败');
          });
        },
        selectStartFid(fid) {
          // 检查index是否有效
          if (this.fileSelect.index === -1) {
            // 创建任务模态框的情况
            this.createTask.taskData['startfid'] = fid;
          } else if (this.fileSelect.index !== null && this.fileSelect.index >= 0 && this.formData.tasklist[this.fileSelect.index]) {
            this.formData.tasklist[this.fileSelect.index]['startfid'] = fid;
          }
          $('#fileSelectModal').modal('hide')
        },
        getShareurl(shareurl, path = {}) {
          return resolveShareurl(shareurl, path);
        },
        formatSuggestionShareId(suggestion) {
          return formatShareIdFromUrl(suggestion && suggestion.shareurl);
        },
        detectNamingMode(task) {
          // 检测是否为顺序命名模式或剧集命名模式
          let isSequenceNaming = false;
          let isEpisodeNaming = false;
          const currentValue = task.pattern;

          if (currentValue !== undefined) {
            isSequenceNaming = currentValue.includes('{}');
            isEpisodeNaming = !isSequenceNaming && currentValue.includes('[]');
          }

          // 只要不是正则命名，强制清空 replace
          if (isSequenceNaming || isEpisodeNaming) {
            task.replace = '';
          }

          if (isSequenceNaming) {
            // 切换到顺序命名模式
            if (!task.use_sequence_naming) {
              task._pattern_backup = task.pattern;
              task._replace_backup = task.replace;
              task.use_sequence_naming = true;
              task.use_episode_naming = false;
            }
            task.sequence_naming = task.pattern;
          } else if (isEpisodeNaming) {
            // 切换到剧集命名模式
            if (!task.use_episode_naming) {
              task._pattern_backup = task.pattern;
              task._replace_backup = task.replace;
              task.use_episode_naming = true;
              task.use_sequence_naming = false;
            }
            task.episode_naming = task.pattern;
          } else {
            // 切换回正则命名模式
            if (task.use_sequence_naming || task.use_episode_naming) {
              task.use_sequence_naming = false;
              task.use_episode_naming = false;
              task.sequence_naming = null;
              task.episode_naming = null;
            }
          }

          // 保存当前值，用于下次比较
          task._lastPatternValue = currentValue;
          
          // 强制Vue更新视图
          this.$forceUpdate();
        },
        // 增加剧集识别模式
        
        // 移除剧集识别模式
        loadHistoryRecords() {
          if (this.isHistoryPageSizeAuto()) {
            this.historyParams.page_size = this.calculateAutoPageSize('history');
          }
          // 构建请求参数
          const params = {
            sort_by: this.historyParams.sortBy || "transfer_time",
            order: this.historyParams.order || "desc",
            page_size: parseInt(this.historyParams.page_size || 15),
            page: this.historyParams.page || 1
          };
          
          // 添加筛选条件
          if (this.historyTaskSelected) {
            params.task_name = this.historyTaskSelected;
          }
          
          if (this.historyNameFilter) {
            params.keyword = this.historyNameFilter;
          }
          
          // 追加状态筛选
          if (!this.prepareStatusFilterParams(params, true)) {
            return;
          }
          
          // 判断筛选条件是否变化，只有变化时才重置页码
          const isFilterChanged = 
            (this._lastTaskFilter !== this.historyTaskSelected) || 
            (this._lastNameFilter !== this.historyNameFilter) ||
            (this._lastStatusFilter !== this.historyStatusFilter);
          
          if (isFilterChanged) {
            // 筛选条件变化时重置为第一页并清空选择
            params.page = 1;
            this.gotoPage = 1;
            this.selectedRecords = [];
            this.lastSelectedRecordIndex = -1;
            this.historyTotalHover = false;
          }
          
          // 记录当前筛选条件
          this._lastTaskFilter = this.historyTaskSelected;
          this._lastNameFilter = this.historyNameFilter;
          this._lastStatusFilter = this.historyStatusFilter;
          
          // 更新当前参数
          this.historyParams = { 
            sortBy: params.sort_by,
            order: params.order,
            page_size: params.page_size,
            page: params.page
          };
          
          axios.get('/history_records', {
            params: params
          }).then(response => {
            if (response.data.success) {
              this.history = response.data.data;

            } else {
              console.error('Error:', response.data.message);
            }
            this.history.hasLoaded = true;
            this.refineAutoPageSizeAfterRender('history');
          }).catch(error => {
            console.error('Error loading history records:', error);
            this.history.hasLoaded = true;
          });
        },
        prepareStatusFilterParams(params, handleEmptyResult = false) {
          if (!this.historyStatusFilter) {
            return true;
          }
          const taskNames = this.getStatusFilteredTaskNames(this.historyStatusFilter);
          if (!taskNames || taskNames.length === 0) {
            if (handleEmptyResult) {
              this.handleEmptyHistoryResult(params.page_size);
            }
            return false;
          }
          params.task_names = JSON.stringify(taskNames);
          return true;
        },
        getStatusFilteredTaskNames(filterValue) {
          if (!filterValue) {
            return [];
          }
          if (filterValue === 'ended_task') {
            const allTaskNames = (this.allTaskNames && this.allTaskNames.length > 0)
              ? this.allTaskNames
              : this.extractTaskNamesFromHistory();
            if (!this.allTaskNames || this.allTaskNames.length === 0) {
              this.loadAllTaskNames();
            }
            const currentNames = new Set();
            (this.formData.tasklist || []).forEach(task => {
              if (task && task.taskname) {
                currentNames.add(task.taskname);
              }
            });
            return allTaskNames.filter(name => name && !currentNames.has(name));
          }
          const matchedNames = new Set();
          (this.formData.tasklist || []).forEach(task => {
            if (!task || !task.taskname) {
              return;
            }
            if (this.filterTaskByStatus(task, filterValue)) {
              matchedNames.add(task.taskname);
            }
          });
          return Array.from(matchedNames);
        },
        extractTaskNamesFromHistory() {
          const names = new Set();
          (this.history.records || []).forEach(record => {
            if (record && record.task_name) {
              names.add(record.task_name);
            }
          });
          return Array.from(names);
        },
        handleEmptyHistoryResult(pageSize) {
          const resolvedPageSize = pageSize || parseInt(this.historyParams.page_size || 15);
          this.history.records = [];
          this.history.pagination = {
            total_records: 0,
            total_pages: 1,
            current_page: 1,
            page_size: resolvedPageSize
          };
          this.history.hasLoaded = true;
          this.historyParams.page = 1;
          this.gotoPage = 1;
          this.selectedRecords = [];
        },
        
        sortHistory(field) {
          // 更新排序参数
          if (this.historyParams.sortBy === field) {
            this.historyParams.order = this.historyParams.order === 'asc' ? 'desc' : 'asc';
          } else {
            this.historyParams.sortBy = field;
            // 保持默认排序顺序为'desc'，与后端一致
            this.historyParams.order = 'desc';
          }
          
          // 构建请求参数
          const params = {
            sort_by: this.historyParams.sortBy,
            order: this.historyParams.order,
            page_size: parseInt(this.historyParams.page_size || 15),
            page: this.historyParams.page || 1
          };
          
          // 添加筛选条件
          if (this.historyTaskSelected) {
            params.task_name = this.historyTaskSelected;
          }
          
          if (this.historyNameFilter) {
            params.keyword = this.historyNameFilter;
          }
          
          if (!this.prepareStatusFilterParams(params, true)) {
            return;
          }
          
          // 重新加载数据，使用当前页和当前设置的排序方式
          axios.get('/history_records', { params })
            .then(response => {
              if (response.data.success) {
                this.history = response.data.data;
                // 确保总页数更新
              } else {
                console.error('排序失败:', response.data.message);
              }
            })
            .catch(error => {
              console.error('排序请求错误:', error);
            });
        },
        
        changePage(page) {
          if (page < 1) page = 1;
          if (page > this.totalPages) page = this.totalPages;
          
          // 更新当前页码
          this.historyParams.page = page;
          this.gotoPage = page;
          
          // 直接请求新页的数据
          const params = {
            sort_by: this.historyParams.sortBy,
            order: this.historyParams.order,
            page_size: parseInt(this.historyParams.page_size),
            page: page
          };
          
          if (this.historyTaskSelected) {
            params.task_name = this.historyTaskSelected;
          }
          
          if (this.historyNameFilter) {
            params.keyword = this.historyNameFilter;
          }
          
          if (!this.prepareStatusFilterParams(params, true)) {
            return;
          }
          
          axios.get('/history_records', { params })
            .then(response => {
              if (response.data.success) {
                this.history = response.data.data;
                
                // 确保页码信息正确反映在UI上
              } else {
                console.error('Error:', response.data.message);
              }
            })
            .catch(error => {
              console.error('Error changing page:', error);
            });
        },
        
        changePageSize() {
          // 重置为第一页
          this.historyParams.page = 1;
          this.gotoPage = 1;
          
          // 构建参数
          const params = {
            sort_by: this.historyParams.sortBy,
            order: this.historyParams.order,
            page_size: parseInt(this.historyParams.page_size),
            page: 1
          };
          
          if (this.historyTaskSelected) {
            params.task_name = this.historyTaskSelected;
          }
          
          if (this.historyNameFilter) {
            params.keyword = this.historyNameFilter;
          }
          
          if (!this.prepareStatusFilterParams(params, true)) {
            return;
          }
          
          // 重新加载数据
          axios.get('/history_records', { params })
            .then(response => {
              if (response.data.success) {
                this.history = response.data.data;
                
                // 确保页码信息正确反映在UI上
              } else {
                console.error('Error:', response.data.message);
              }
            })
            .catch(error => {
              console.error('Error changing page size:', error);
            });
        },
        
        changePageSizeTo(size) {
          localStorage.setItem('quarkAutoSave_pageSize', size.toString());
          if (size === 'auto') {
            this.applyHistoryAutoPageSize({ resetPage: true });
            return;
          }
          this.historyParams.page_size = size === 'all' ? 99999 : size;
          this.changePageSize();
        },

        // 桌面端是否支持「自动」分页（窄屏/移动端不展示该选项）
        isDesktopPaginationAutoSupported() {
          return typeof window !== 'undefined' && window.innerWidth > 768;
        },
        isHistoryPageSizeAuto() {
          return localStorage.getItem('quarkAutoSave_pageSize') === 'auto';
        },
        isFileManagerPageSizeAuto() {
          return localStorage.getItem('quarkAutoSave_fileManagerPageSize') === 'auto';
        },
        getHistoryPageSizeOptions() {
          const base = [15, 30, 50, 100, 500, 1000, 'all'];
          return this.isDesktopPaginationAutoSupported() ? ['auto'].concat(base) : base;
        },
        getFileManagerPageSizeOptions() {
          const base = [15, 30, 50, 100, 500, 1000, 'all'];
          return this.isDesktopPaginationAutoSupported() ? ['auto'].concat(base) : base;
        },
        getHistoryPageSizeOptionLabel(size) {
          if (size === 'auto') return '自动分页';
          if (size === 'all') return '全部记录';
          return size + ' 条/页';
        },
        getFileManagerPageSizeOptionLabel(size) {
          if (size === 'auto') return '自动分页';
          if (size === 'all') return '全部项目';
          return size + ' 项/页';
        },
        getHistoryPageSizeButtonLabel() {
          if (this.isHistoryPageSizeAuto()) return '自动分页';
          if (this.historyParams.page_size === 99999) return '全部记录';
          return this.historyParams.page_size + ' 条/页';
        },
        getFileManagerPageSizeButtonLabel() {
          if (this.isFileManagerPageSizeAuto()) return '自动分页';
          if (this.fileManager.pageSize === 99999) return '全部项目';
          return this.fileManager.pageSize + ' 项/页';
        },
        // 根据当前可视区域动态计算每页条数/项数（预留分页控制区域）
        calculateAutoPageSize(context) {
          const tableRefName = context === 'history' ? 'historyTableContainer' : 'fileManagerTableContainer';
          const paginationRefName = context === 'history' ? 'historyPaginationContainer' : 'fileManagerPaginationContainer';
          const tableContainer = this.$refs[tableRefName];
          const paginationEl = this.$refs[paginationRefName];
          const fallback = context === 'history'
            ? (parseInt(this.historyParams.page_size, 10) || 15)
            : (parseInt(this.fileManager.pageSize, 10) || 15);

          if (!tableContainer || !paginationEl || typeof window === 'undefined') {
            return fallback;
          }

          const tableEl = tableContainer.querySelector('table');
          if (!tableEl) {
            return fallback;
          }

          const thead = tableEl.querySelector('thead');
          const tbody = tableEl.querySelector('tbody');
          const viewportBottom = window.innerHeight;
          const theadRect = thead ? thead.getBoundingClientRect() : null;
          // 数据行起点：表头在视口内时从表头下方算起；表头已滚出视口时从视口顶部算起，避免滚动后高估可用高度
          let rowsStartY = 0;
          if (theadRect) {
            if (theadRect.bottom > 0) {
              rowsStartY = theadRect.bottom;
            }
          } else {
            rowsStartY = Math.max(tableContainer.getBoundingClientRect().top, 0);
          }
          const paginationStyle = window.getComputedStyle(paginationEl);
          const paginationMarginTop = parseFloat(paginationStyle.marginTop) || 0;
          const paginationReserved = paginationEl.offsetHeight + paginationMarginTop + 8;
          const availableHeight = viewportBottom - rowsStartY - paginationReserved;

          if (availableHeight <= 0) {
            return 5;
          }

          let rowHeight = 42;
          let hasMeasuredRow = false;
          if (tbody) {
            const rows = tbody.querySelectorAll('tr');
            for (let i = 0; i < rows.length; i++) {
              const row = rows[i];
              if (row.querySelector('td[colspan]')) {
                continue;
              }
              const measuredHeight = row.getBoundingClientRect().height;
              if (measuredHeight > 0) {
                rowHeight = measuredHeight;
                hasMeasuredRow = true;
                break;
              }
            }
          }

          rowHeight = Math.max(rowHeight, 32);
          const calculated = Math.floor(availableHeight / rowHeight);
          const pageSize = Math.max(5, Math.min(1000, calculated));

          // 无真实行高时略保守，避免首次估算偏大导致溢出
          if (!hasMeasuredRow && pageSize > 5) {
            return Math.max(5, pageSize - 1);
          }
          return pageSize;
        },
        // 切换到自动分页前滚回顶部，确保测量基于页面初始布局
        scrollToTopForAutoPageSizeMeasure(callback) {
          if (typeof window === 'undefined') {
            if (typeof callback === 'function') {
              callback();
            }
            return;
          }
          if (window.scrollY > 0) {
            window.scrollTo(0, 0);
          }
          const self = this;
          requestAnimationFrame(function() {
            self.$nextTick(function() {
              if (typeof callback === 'function') {
                callback();
              }
            });
          });
        },
        applyHistoryAutoPageSize(options) {
          const opts = options || {};
          const resetPage = opts.resetPage !== false;
          const self = this;
          const applySize = function() {
            const newSize = self.calculateAutoPageSize('history');
            const prevSize = self.historyParams.page_size;
            self.historyParams.page_size = newSize;
            if (resetPage) {
              self.historyParams.page = 1;
              self.gotoPage = 1;
              self.changePageSize();
              return;
            }
            if (newSize === prevSize) {
              return;
            }
            const oldStart = (self.historyParams.page - 1) * prevSize;
            const newPage = Math.max(1, Math.floor(oldStart / newSize) + 1);
            self.historyParams.page = newPage;
            self.gotoPage = newPage;
            self.changePage(newPage);
          };
          if (resetPage) {
            this.scrollToTopForAutoPageSizeMeasure(applySize);
            return;
          }
          this.$nextTick(applySize);
        },
        applyFileManagerAutoPageSize(options) {
          const opts = options || {};
          const resetPage = opts.resetPage !== false;
          const self = this;
          const applySize = function() {
            const newSize = self.calculateAutoPageSize('filemanager');
            const prevSize = self.fileManager.pageSize;
            self.fileManager.pageSize = newSize;
            if (resetPage) {
              self.fileManager.currentPage = 1;
              self.loadFileListWithoutLoading(self.fileManager.currentFolder);
              return;
            }
            if (newSize === prevSize) {
              return;
            }
            const oldStart = (self.fileManager.currentPage - 1) * prevSize;
            const newPage = Math.max(1, Math.floor(oldStart / newSize) + 1);
            self.fileManager.currentPage = newPage;
            self.loadFileListWithoutLoading(self.fileManager.currentFolder);
          };
          if (resetPage) {
            this.scrollToTopForAutoPageSizeMeasure(applySize);
            return;
          }
          this.$nextTick(applySize);
        },
        refineAutoPageSizeAfterRender(context) {
          if (context === 'history' && !this.isHistoryPageSizeAuto()) return;
          if (context === 'filemanager' && !this.isFileManagerPageSizeAuto()) return;
          if (this._autoPageSizeRefining) return;

          const self = this;
          this.$nextTick(function() {
            const newSize = self.calculateAutoPageSize(context);
            const currentSize = context === 'history'
              ? self.historyParams.page_size
              : self.fileManager.pageSize;
            if (!newSize || newSize === currentSize) {
              return;
            }

            self._autoPageSizeRefining = true;
            if (context === 'history') {
              self.historyParams.page_size = newSize;
              self.historyParams.page = 1;
              self.gotoPage = 1;
              self.changePageSize();
            } else {
              self.fileManager.pageSize = newSize;
              self.fileManager.currentPage = 1;
              self.loadFileListWithoutLoading(self.fileManager.currentFolder);
            }
            self.$nextTick(function() {
              self._autoPageSizeRefining = false;
            });
          });
        },
        refreshActiveTabAutoPageSize(options) {
          if (this.activeTab === 'history' && this.isHistoryPageSizeAuto()) {
            this.applyHistoryAutoPageSize(options || { resetPage: false });
          } else if (this.activeTab === 'filemanager' && this.isFileManagerPageSizeAuto()) {
            this.applyFileManagerAutoPageSize(options || { resetPage: false });
          }
        },
        // 监听窗口/视口高度变化，自动模式时实时重算分页大小
        setupAutoPageSizeResizeListener() {
          const self = this;
          if (this._onAutoPageSizeResize) {
            return;
          }
          this._lastAutoPageSizeViewportHeight = window.innerHeight;
          this._onAutoPageSizeResize = this.debounce(function() {
            const heightChanged = window.innerHeight !== self._lastAutoPageSizeViewportHeight;
            self._lastAutoPageSizeViewportHeight = window.innerHeight;
            if (heightChanged) {
              self.refreshActiveTabAutoPageSize({ resetPage: false });
            }
          }, 100);
          window.addEventListener('resize', this._onAutoPageSizeResize);
          if (window.visualViewport) {
            window.visualViewport.addEventListener('resize', this._onAutoPageSizeResize);
          }
          if (window.ResizeObserver) {
            this._autoPageSizeResizeObserver = new ResizeObserver(function() {
              self._onAutoPageSizeResize();
            });
            const observeTarget = document.documentElement;
            if (observeTarget) {
              this._autoPageSizeResizeObserver.observe(observeTarget);
            }
          }
        },
        teardownAutoPageSizeResizeListener() {
          if (this._onAutoPageSizeResize) {
            window.removeEventListener('resize', this._onAutoPageSizeResize);
            if (window.visualViewport) {
              window.visualViewport.removeEventListener('resize', this._onAutoPageSizeResize);
            }
            this._onAutoPageSizeResize = null;
          }
          if (this._autoPageSizeResizeObserver) {
            this._autoPageSizeResizeObserver.disconnect();
            this._autoPageSizeResizeObserver = null;
          }
        },
        restoreHistoryPageSizeFromStorage() {
          const savedPageSize = localStorage.getItem('quarkAutoSave_pageSize');
          if (savedPageSize === 'auto') {
            // 自动模式在页面渲染后、加载数据时再计算具体条数
            return;
          }
          if (savedPageSize) {
            this.historyParams.page_size = savedPageSize === 'all' ? 99999 : parseInt(savedPageSize, 10);
          }
        },
        restoreFileManagerPageSizeFromStorage() {
          const savedPageSize = localStorage.getItem('quarkAutoSave_fileManagerPageSize');
          if (savedPageSize === 'auto') {
            return;
          }
          if (savedPageSize) {
            this.fileManager.pageSize = savedPageSize === 'all' ? 99999 : parseInt(savedPageSize, 10);
          }
        },

        // 获取数字输入框宽度量尺（季数、分页跳转等共用）
        _getNumericInputWidthRuler(el) {
          let ruler = document.getElementById('numeric-input-width-ruler');
          if (!ruler) {
            ruler = document.createElement('span');
            ruler.id = 'numeric-input-width-ruler';
            ruler.style.position = 'absolute';
            ruler.style.visibility = 'hidden';
            ruler.style.whiteSpace = 'pre';
            document.body.appendChild(ruler);
          }
          if (el) {
            ruler.style.font = window.getComputedStyle(el).font;
          }
          return ruler;
        },
        // 根据文本内容测量数字输入框宽度，最小 32px（读取元素实际左右内边距与边框）
        measureNumericInputWidth(el, val) {
          try {
            if (!el) return 32;
            const ruler = this._getNumericInputWidthRuler(el);
            ruler.textContent = String(val || '1');
            const textWidth = ruler.getBoundingClientRect().width;
            const style = window.getComputedStyle(el);
            const paddingX = (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
            const borderX = (parseFloat(style.borderLeftWidth) || 0) + (parseFloat(style.borderRightWidth) || 0);
            return Math.max(32, Math.ceil(textWidth + paddingX + borderX));
          } catch (e) { return 32; }
        },
        // 分页跳转输入框：根据输入内容自适应宽度
        autoSizeJumpPageInput(e, context) {
          try {
            const el = e && e.target;
            if (!el) return;
            const px = this.measureNumericInputWidth(el, el.value);
            const widthStr = px + 'px';
            if (context === 'history') {
              this.historyJumpInputWidth = widthStr;
            } else if (context === 'fileManager') {
              this.fileManagerJumpInputWidth = widthStr;
            }
          } catch (err) {}
        },
        // 程序更新 gotoPage 后同步跳转输入框宽度
        updateJumpPageInputWidth(context, val) {
          this.$nextTick(() => {
            try {
              const selector = context === 'history'
                ? '.pagination-jump-page-input-history'
                : '.pagination-jump-page-input-filemanager';
              const el = document.querySelector(selector);
              if (!el) return;
              const px = this.measureNumericInputWidth(el, val != null ? val : el.value);
              const widthStr = px + 'px';
              if (context === 'history') {
                this.historyJumpInputWidth = widthStr;
              } else if (context === 'fileManager') {
                this.fileManagerJumpInputWidth = widthStr;
              }
            } catch (e) {}
          });
        },
        
        getVisiblePageNumbers() {
          const total = parseInt(this.totalPages) || 1;
          const current = parseInt(this.historyParams.page) || 1;
          // 根据屏幕宽度动态调整显示的页码数：移动端显示较少页码，桌面端显示较多页码
          const isMobile = window.innerWidth <= 768;
          const delta = isMobile ? 1 : 2; // 移动端左右各显示1个页码，桌面端左右各显示2个页码
          
          // 处理特殊情况
          if (total <= 1) return [];
          
          let range = [];
          
          // 移动端简化逻辑：只显示当前页附近的少数页码
          if (isMobile) {
            // 移动端：最多显示4个中间页码按钮（不包括第1页和最后1页），总共5个页码
            if (current <= 4) {
              // 当前页在前面时，显示 1, 2, 3, 4
              for (let i = 2; i <= Math.min(4, total - 1); i++) {
                range.push(i);
              }
            } else if (current >= total - 3) {
              // 当前页在后面时，显示倒数几页
              for (let i = Math.max(2, total - 3); i <= total - 1; i++) {
                range.push(i);
              }
            } else {
              // 当前页在中间时，显示当前页前后各1页，总共3个中间页码
              range.push(current - 1);
              range.push(current);
              range.push(current + 1);
            }
          } else {
            // 桌面端保持原有逻辑
            let rangeStart = Math.max(2, current - delta);
            let rangeEnd = Math.min(total - 1, current + delta);
            
            // 调整范围，确保显示足够的页码
            if (rangeEnd - rangeStart < delta * 2) {
              if (current - rangeStart < delta) {
                // 当前页靠近开始，扩展结束范围
                rangeEnd = Math.min(total - 1, rangeStart + delta * 2);
              } else {
                // 当前页靠近结束，扩展开始范围
                rangeStart = Math.max(2, rangeEnd - delta * 2);
              }
            }
            
            // 生成页码数组
            for (let i = rangeStart; i <= rangeEnd; i++) {
              range.push(i);
            }
          }
          
          return range;
        },
        isTextTruncated(text, recordIndex, field) {
          if (!this.filteredHistoryRecords[recordIndex]) return false;
          
          // 确保文本是字符串类型
          const str = String(text || '');
          
          // 先检查文本是否有足够长度，太短的文本肯定不需要展开
          if (str.length <= 20) return false;
          
          // 从记录的_isOverflowing属性中获取溢出状态
          const record = this.filteredHistoryRecords[recordIndex];
          
          // 如果已经展开了，那么我们认为它可能是需要截断的
          if (record._expandedFields && record._expandedFields.includes(field)) {
            return true;
          }
          
          return record._isOverflowing && record._isOverflowing[field];
        },
        toggleExpand(index, field, event) {
          // 阻止事件冒泡，避免触发行选择
          if (event) {
            event.stopPropagation();
          }
          
          // 获取当前记录
          const record = this.filteredHistoryRecords[index];
          // 初始化_expandedFields属性（如果不存在）
          if (!record._expandedFields) {
            record['_expandedFields'] = [];
          }
          
          // 检查字段是否已经展开
          const fieldIndex = record._expandedFields.indexOf(field);
          const isExpanding = fieldIndex === -1;
          
          // 所有可能需要展开的字段
          const allFields = ['task_name', 'original_name', 'renamed_to'];
          
          if (isExpanding) {
            // 如果是展开操作，展开该行所有超长字段
            allFields.forEach(fieldName => {
              // 只有超长的字段才需要展开
              if (this.isTextTruncated(record[fieldName], index, fieldName) && 
                  !record._expandedFields.includes(fieldName)) {
                record._expandedFields.push(fieldName);
              }
            });
          } else {
            // 如果是收起操作，收起该行所有字段
            record._expandedFields = [];
          }
          
          // 在下一个DOM更新周期中强制重新检测溢出状态
          this.$nextTick(() => {
            // 确保_isOverflowing属性存在
            if (!record._isOverflowing) {
              record['_isOverflowing'] = {};
            }
            
            // 在收起状态下，通过设置为true确保展开按钮依然可见
            allFields.forEach(fieldName => {
              if (!isExpanding) {
                record._isOverflowing[fieldName] = true;
              }
            });
          });
        },
        loadAllTaskNames() {
          // 向后端请求获取所有可用的任务名称
          axios.get('/history_records', {
            params: {
              get_all_task_names: true,
              page_size: 1,  // 只需要任务名称，不需要大量记录
              page: 1
            }
          }).then(response => {
            if (response.data.success && response.data.data.all_task_names) {
              this.allTaskNames = this.sortTaskNamesByPinyin(response.data.data.all_task_names);
            } else {
              // 如果API失败，回退到从当前页记录中提取任务名称
              if (this.history.records && this.history.records.length > 0) {
                const taskNames = new Set();
                this.history.records.forEach(record => {
                  if (record.task_name) {
                    taskNames.add(record.task_name);
                  }
                });
                this.allTaskNames = this.sortTaskNamesByPinyin([...taskNames]);
              }
            }
          }).catch(error => {
            // 如果API请求出错，回退到从当前页记录中提取任务名称
            if (this.history.records && this.history.records.length > 0) {
              const taskNames = new Set();
              this.history.records.forEach(record => {
                if (record.task_name) {
                  taskNames.add(record.task_name);
                }
              });
              this.allTaskNames = this.sortTaskNamesByPinyin([...taskNames]);
            }
          });
        },
        async loadTaskLatestInfo() {
          // 获取所有任务的最新转存信息（包括日期和文件）
          try {
            const response = await axios.get('/task_latest_info');
            if (response.data.success) {
              this.taskLatestRecords = response.data.data.latest_records;
              this.taskLatestFiles = response.data.data.latest_files;
              
              // 构建进度映射，确保基于日期的集数统计能正常工作
              this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(this.taskLatestFiles || {});
              this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
              
              // 同时加载 episodes 数据，确保基于日期的集数统计能正常工作
              try {
                await this.loadCalendarEpisodesLocal();
              } catch (e) {
                console.warn('加载 episodes 数据失败:', e);
              }
            } else {
              console.error('获取任务最新信息失败:', response.data.message);
            }
          } catch (error) {
            console.error('获取任务最新信息失败:', error);
          }
        },
        // 加载任务列表的元数据信息（用于热更新海报和元数据）
        // 优化：增加超时时间、重试机制和更好的错误处理
        async loadTasklistMetadata(retryCount = 0) {
          // 如果正在加载，避免重复请求
          if (this.tasklist.isLoadingMetadata) {
            return;
          }
          
          const maxRetries = 2; // 最多重试2次
          const timeout = 30000; // 增加到30秒超时
          
          try {
            this.tasklist.isLoadingMetadata = true;
            // 加载任务信息，获取元数据和海报信息
            const tasksResponse = await axios.get('/api/calendar/tasks', {
              timeout: timeout,
              // 添加重试配置
              validateStatus: function (status) {
                // 对于5xx错误，允许重试
                return status < 500;
              }
            });
            
            if (tasksResponse.data && tasksResponse.data.success) {
              // 更新任务映射，确保海报视图能正确显示元数据
              this.setCalendarTasks(tasksResponse.data.data.tasks);
              
              // 更新内容类型，确保类型筛选按钮能热更新
              const rawTypes = tasksResponse.data.data.content_types || [];
              this.updateContentTypes(rawTypes);
              
              // 更新任务列表的内容类型
              this.tasklist.contentTypes = this.calendar.contentTypes;
              
              // 标记元数据已加载
              this.tasklist.hasLoadedMetadata = true;
            } else {
              // 响应成功但数据不成功，尝试重试
              if (retryCount < maxRetries) {
                console.warn(`加载任务列表元数据失败，${1000 * (retryCount + 1)}ms后重试...`);
                await new Promise(resolve => setTimeout(resolve, 1000 * (retryCount + 1)));
                this.tasklist.isLoadingMetadata = false;
                return this.loadTasklistMetadata(retryCount + 1);
              } else {
                console.warn('加载任务列表元数据失败: 响应数据无效', tasksResponse.data);
                this.tasklist.hasLoadedMetadata = true;
              }
            }
          } catch (error) {
            // 网络错误或超时，尝试重试
            if (retryCount < maxRetries && (error.code === 'ECONNABORTED' || error.code === 'NETWORK_ERROR' || !error.response)) {
              console.warn(`加载任务列表元数据失败（${error.message}），${1000 * (retryCount + 1)}ms后重试...`);
              await new Promise(resolve => setTimeout(resolve, 1000 * (retryCount + 1)));
              this.tasklist.isLoadingMetadata = false;
              return this.loadTasklistMetadata(retryCount + 1);
            } else {
              console.warn('加载任务列表元数据失败:', error);
              // 即使失败也标记为已尝试加载，避免一直阻塞
              // 如果已有缓存数据，保持显示，不重置
              if (!this.calendar.tasks || this.calendar.tasks.length === 0) {
                this.tasklist.hasLoadedMetadata = true;
              }
            }
          } finally {
            this.tasklist.isLoadingMetadata = false;
          }
        },
        // 触发热更新（保存配置后调用）
        async triggerTasklistHotUpdate() {
          try {
            // 如果当前是任务列表页面，只刷新元数据，不重新加载任务列表
            if (this.activeTab === 'tasklist') {
              await this.loadTasklistMetadata();
            }
            
            // 如果当前是追剧日历页面，只重读服务端本地缓存（TMDB 由服务端定时刷新）
            if (this.activeTab === 'calendar') {
              try {
                const tasksResponse = await axios.get('/api/calendar/tasks');
                if (tasksResponse.data && tasksResponse.data.success) {
                  this.setCalendarTasks(tasksResponse.data.data.tasks);
                  this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                  this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                  const rawTypes = tasksResponse.data.data.content_types || [];
                  this.updateContentTypes(rawTypes);
                }
              } catch (e) {}
              try { await this.loadCalendarEpisodesLocal(); } catch (e) {}
              try { await this.loadTodayUpdatesLocal(); } catch (e) {}
              this.initializeCalendarDates();
            }
          } catch (error) {
            console.warn('触发热更新失败:', error);
          }
        },
        // 启动任务列表后台监听：优先使用SSE，失败时回退轮询
        startTasklistAutoWatch() {
          try {
            // 先停止现有的轮询
            this.stopTasklistAutoWatch();
            
            // 建立 SSE 连接，实时感知任务列表变化（成功建立后停用轮询，失败时回退轮询）
            try {
              // 使用全局 SSE 单例
              this.ensureGlobalSSE();
              if (this.appSSE && !this.tasklistSSEListenerAdded) {
                const onTasklistChanged = async (ev) => {
                  try {
                    // 解析变更原因（后端通过 SSE data 传递）
                    let changeReason = '';
                    try { changeReason = JSON.parse(ev && ev.data || '{}').reason || ''; } catch (e) {}

                    // 先拉取最新转存信息并重建映射
                    try {
                      const latestRes = await axios.get('/task_latest_info');
                      if (latestRes.data && latestRes.data.success) {
                        const latestFiles = latestRes.data.data.latest_files || {};
                        this.taskLatestFiles = latestFiles;
                        this.taskLatestRecords = latestRes.data.data.latest_records || {};
                      }
                    } catch (e) {}
                    
                    // 重新加载任务元数据，确保海报和元数据能热更新
                    try {
                      await this.loadTasklistMetadata();
                    } catch (e) {}
                    
                    // 如果是任务相关的变更，也更新任务列表数据
                    if (changeReason === 'edit_metadata' || changeReason === 'task_updated') {
                      try {
                        const dataRes = await axios.get('/data');
                        if (dataRes.data && dataRes.data.success) {
                          const cfg = dataRes.data.data || {};
                          const oldTaskCount = (this.formData.tasklist || []).length;
                          if (this.configModified) return;
                          this.replaceConfiguredTasklist(cfg.tasklist || []);
                          this.snapshotTaskShareResourceIds();
                          // 同步任务名集合用于筛选
                          this.calendar.taskNames = (this.formData.tasklist || []).map(t => t.taskname).filter(Boolean);
                          // 如任务数量变化，重建与任务相关的最新文件映射的键集合
                          if ((this.formData.tasklist || []).length !== oldTaskCount) {
                            try {
                              this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(this.taskLatestFiles || {});
                            } catch (e) {}
                          }
                        }
                      } catch (e) {}
                    }
                  } catch (e) {}
                };
                this.onTasklistChangedHandler = onTasklistChanged;
                this.appSSE.addEventListener('calendar_changed', onTasklistChanged);
                this.tasklistSSEListenerAdded = true;
                // onopen/onerror 已集中在 ensureGlobalSSE，无需重复设置
              }
            } catch (e) {
              // 忽略 SSE 失败，继续使用轮询
            }
          } catch (e) {
            console.warn('启动任务列表后台监听失败:', e);
          }
        },
        // 停止任务列表后台监听
        stopTasklistAutoWatch() {
          try {
            // 关闭SSE连接
            if (this.tasklistSSE) {
              this.tasklistSSE.close();
              this.tasklistSSE = null;
            }
            // 停止轮询
            if (this.tasklistAutoWatchTimer) {
              clearInterval(this.tasklistAutoWatchTimer);
              this.tasklistAutoWatchTimer = null;
            }
          } catch (e) {
            console.warn('停止任务列表后台监听失败:', e);
          }
        },
        getTaskLatestRecordDisplay(task) {
          // 获取任务最新记录的显示文本
          const latestRecord = this.getTaskLatestRecord(task);
          return latestRecord ? latestRecord.display : '';
        },
        isTaskUpdatedToday(task) {
          // 检查任务是否在今天更新
          const latestRecord = this.getTaskLatestRecord(task);
          if (!latestRecord || !latestRecord.full) {
            return false;
          }

          // 获取今天的完整日期，格式为 YYYY-MM-DD
          const today = new Date();
          const todayFormatted = today.getFullYear() + '-' +
                                String(today.getMonth() + 1).padStart(2, '0') + '-' +
                                String(today.getDate()).padStart(2, '0');

          return latestRecord.full === todayFormatted;
        },
        isRecordUpdatedToday(record) {
          // 检查转存记录是否在今天更新
          if (!record || !record.transfer_time_readable) {
            return false;
          }

          // 获取今天的日期，格式为 YYYY-MM-DD
          const today = new Date();
          const todayFormatted = today.getFullYear() + '-' +
                                String(today.getMonth() + 1).padStart(2, '0') + '-' +
                                String(today.getDate()).padStart(2, '0');

          // 从 transfer_time_readable 中提取日期部分（格式通常为 "YYYY-MM-DD HH:MM:SS"）
          const recordDate = record.transfer_time_readable.split(' ')[0];

          return recordDate === todayFormatted;
        },
        isFileUpdatedToday(file) {
          // 检查文件是否在今天更新（基于修改日期）
          if (!file || !file.updated_at) {
            return false;
          }

          // 获取今天的日期，格式为 YYYY-MM-DD
          const today = new Date();
          const todayFormatted = today.getFullYear() + '-' +
                                String(today.getMonth() + 1).padStart(2, '0') + '-' +
                                String(today.getDate()).padStart(2, '0');

          // 使用与 formatDate 方法相同的逻辑处理时间戳
          try {
            const fileDate = new Date(file.updated_at);
            const fileDateFormatted = fileDate.getFullYear() + '-' +
                                     String(fileDate.getMonth() + 1).padStart(2, '0') + '-' +
                                     String(fileDate.getDate()).padStart(2, '0');

            return fileDateFormatted === todayFormatted;
          } catch (error) {
            console.error('处理文件时间戳时出错:', error, file.updated_at);
            return false;
          }
        },
        shouldShowTodayIndicator() {
          // 检查是否应该显示当日更新图标
          return this.formData.button_display.today_update_indicator !== 'disabled';
        },
        getTodayIndicatorClass() {
          // 获取当日更新图标的CSS类
          if (this.formData.button_display.today_update_indicator === 'hover') {
            return 'hover-only';
          }
          return '';
        },
        openDatePicker(index) {
          // 使用$refs访问对应的日期选择器并打开它
          const dateRef = this.$refs[`enddate_${index}`];
          if (dateRef && dateRef[0]) {
            // 由于Vue的ref在v-for中会返回一个数组，所以我们需要访问第一个元素
            dateRef[0].showPicker();
            
            // 点击按钮后立即使按钮失去焦点
            document.activeElement.blur();
          }
        },
        toggleCloudSaverPassword() {
          this.showCloudSaverPassword = !this.showCloudSaverPassword;
        },
        toggleWebuiPassword() {
          this.showWebuiPassword = !this.showWebuiPassword;
        },
        togglePageWidth() {
          // 循环切换页面宽度模式：窄 -> 中 -> 宽 -> 窄
          if (this.pageWidthMode === 'narrow') {
            this.pageWidthMode = 'medium';
          } else if (this.pageWidthMode === 'medium') {
            this.pageWidthMode = 'wide';
          } else {
            this.pageWidthMode = 'narrow';
          }
          // 保存用户选择到本地存储
          localStorage.setItem('quarkAutoSave_pageWidthMode', this.pageWidthMode);
          // 应用页面宽度类
          document.body.classList.remove('page-width-narrow', 'page-width-medium', 'page-width-wide');
          document.body.classList.add('page-width-' + this.pageWidthMode);
        },
        showToast(message) {
          this.toastMessage = message;
          $(this.$refs.toast).toast('show');
        },

        // ---- PWA：安装 / 更新 / 离线提示 ----
        // 触发浏览器安装（需用户手势；iOS 不支持，走「分享 → 添加到主屏幕」提示）
        pwaInstall() {
          installApp();
        },
        // 应用新版本：先清掉「配置已修改」标记，避免刷新时弹出原生确认框
        pwaApplyUpdate() {
          this.configModified = false;
          applyUpdate();
        },
        // 关闭「发现新版本」提示（Service Worker 仍处于 waiting，可稍后再次刷新）
        pwaDismissUpdate() {
          this.pwa = { ...this.pwa, showUpdate: false };
        },
        // 关闭安装提示：7 天内不再展示
        pwaDismissInstall() {
          dismissInstallHint();
          this.pwa = {
            ...this.pwa,
            showInstallHint: false,
            showIosHint: false
          };
        },
        // 退出登录前清理业务缓存（Service Worker 侧也会在处理 /logout 时再清一次）
        pwaPrepareLogout() {
          clearRuntimeCaches();
        },
        toggleFloatingActions() {
          this.floatingActionsExpanded = !this.floatingActionsExpanded;
        },
        closeFloatingActions() {
          this.floatingActionsExpanded = false;
        },
        checkPreviewScrollbar() {
          // 检查命名预览界面的滚动条状态
          const fileSelectModal = document.getElementById('fileSelectModal');
          if (fileSelectModal && fileSelectModal.getAttribute('data-modal-type') === 'preview') {
            // 查找命名预览模式的内容容器
            const contentContainers = fileSelectModal.querySelectorAll('.modal-body > div:not(.alert-warning)');
            
            contentContainers.forEach(container => {
              // 检查是否有水平滚动条（滚动宽度大于客户端宽度）
              if (container.scrollWidth > container.clientWidth) {
                container.classList.add('has-scrollbar');
              } else {
                container.classList.remove('has-scrollbar');
              }
            });
          }
        },
        isModalTextTruncated(text, fileIndex, field) {
          if (!this.fileSelect.fileList[fileIndex]) return false;
          
          // 确保文本是字符串类型
          const str = String(text || '');
          
          // 先检查文本是否有足够长度，太短的文本肯定不需要展开
          if (str.length <= 20) return false;
          
          // 从文件的_isOverflowing属性中获取溢出状态
          const file = this.fileSelect.fileList[fileIndex];
          
          // 如果已经展开了，那么我们认为它可能是需要截断的
          if (file._expandedFields && file._expandedFields.includes(field)) {
            return true;
          }
          
          return file._isOverflowing && file._isOverflowing[field];
        },
        toggleModalExpand(index, field, event) {
          // 阻止事件冒泡，避免触发行选择
          if (event) {
            event.stopPropagation();
          }
          
          // 获取当前文件
          const file = this.fileSelect.fileList[index];
          // 初始化_expandedFields属性（如果不存在）
          if (!file._expandedFields) {
            file['_expandedFields'] = [];
          }
          
          // 检查字段是否已经展开
          const fieldIndex = file._expandedFields.indexOf(field);
          const isExpanding = fieldIndex === -1;
          
          // 所有可能需要展开的字段
          const allFields = ['file_name', 'file_name_re'];
          
          if (isExpanding) {
            // 如果是展开操作，展开该行所有超长字段
            allFields.forEach(fieldName => {
              // 只有超长的字段才需要展开
              if (this.isModalTextTruncated(file[fieldName] || (fieldName === 'file_name_re' ? '×' : ''), index, fieldName) && 
                  !file._expandedFields.includes(fieldName)) {
                file._expandedFields.push(fieldName);
              }
            });
          } else {
            // 如果是收起操作，收起该行所有字段
            file._expandedFields = [];
          }
          
          // 在下一个DOM更新周期中强制重新检测溢出状态
          this.$nextTick(() => {
            // 确保_isOverflowing属性存在
            if (!file._isOverflowing) {
              file['_isOverflowing'] = {};
            }
            
            // 在收起状态下，通过设置为true确保展开按钮依然可见
            allFields.forEach(fieldName => {
              if (!isExpanding) {
                file._isOverflowing[fieldName] = true;
              }
            });
            
            // 强制更新视图
            this.$forceUpdate();
          });
        },
        // 文件选择模态框的排序方法
        sortFileList(field) {
          // 切换排序方向
          if (this.fileSelect.sortBy === field) {
            this.fileSelect.sortOrder = this.fileSelect.sortOrder === 'asc' ? 'desc' : 'asc';
          } else {
            this.fileSelect.sortBy = field;
            // 默认降序（除了文件名外）
            this.fileSelect.sortOrder = field === 'file_name' ? 'asc' : 'desc';
          }

          // 按选定字段和顺序对文件列表进行排序
          this.fileSelect.fileList.sort((a, b) => {
            if (field === 'file_name') {
              // 检查当前模态框类型，选择起始文件模态框使用全局文件排序函数
              const modalType = document.getElementById('fileSelectModal').getAttribute('data-modal-type');
              if (modalType === 'start-file') {
                // 选择起始文件模态框：按过滤状态和类型排序
                // 1. 检查过滤状态 - 包括没有file_name_re字段的情况
                const aFiltered = !a.file_name_re || a.file_name_re === '×' || a.file_name_re.startsWith('×');
                const bFiltered = !b.file_name_re || b.file_name_re === '×' || b.file_name_re.startsWith('×');

                // 无论升序还是降序，未被过滤的项目都排在前面，被过滤的项目排在后面
                if (!aFiltered && bFiltered) return -1;
                if (aFiltered && !bFiltered) return 1;

                // 2. 在同一过滤状态内，文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;

                // 使用全局文件排序函数
                const ka = getFileSortKey(a), kb = getFileSortKey(b);
                for (let i = 0; i < ka.length; ++i) {
                  if (ka[i] !== kb[i]) return this.fileSelect.sortOrder === 'asc' ? (ka[i] > kb[i] ? 1 : -1) : (ka[i] < kb[i] ? 1 : -1);
                }
                return 0;
              } else if (modalType === 'source' || modalType === 'target' || modalType === 'move') {
                // 选择文件夹的模态框（选择需转存的文件夹、选择保存到的文件夹、选择移动到的文件夹）
                // 文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;
                // 根据类型使用不同的排序键顺序
                const kaRaw = getFileSortKey(a), kbRaw = getFileSortKey(b);
                let ka, kb;
                if (a.dir && b.dir) {
                  // 文件夹：日期、上中下、拼音、更新时间（去掉期数/集数）
                  // [date_value, episode_value, segment_value, update_time, pinyin_sort_key]
                  // 调整为：[date_value, segment_value, pinyin_sort_key, update_time]
                  ka = [kaRaw[0], kaRaw[2], kaRaw[4], kaRaw[3]];
                  kb = [kbRaw[0], kbRaw[2], kbRaw[4], kbRaw[3]];
                } else {
                  // 文件：日期、期数、上中下、拼音、更新时间
                  // [date_value, episode_value, segment_value, update_time, pinyin_sort_key]
                  // 调整为：[date_value, episode_value, segment_value, pinyin_sort_key, update_time]
                  ka = [kaRaw[0], kaRaw[1], kaRaw[2], kaRaw[4], kaRaw[3]];
                  kb = [kbRaw[0], kbRaw[1], kbRaw[2], kbRaw[4], kbRaw[3]];
                }
                for (let i = 0; i < ka.length; ++i) {
                  if (ka[i] !== kb[i]) return this.fileSelect.sortOrder === 'asc' ? (ka[i] > kb[i] ? 1 : -1) : (ka[i] < kb[i] ? 1 : -1);
                }
                return 0;
              } else {
                // 其他模态框：文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;
                // 其他模态框：使用与任务列表一致的自然排序算法
                const ka = getFileSortKey(a), kb = getFileSortKey(b);
                for (let i = 0; i < ka.length; ++i) {
                  if (ka[i] !== kb[i]) return this.fileSelect.sortOrder === 'asc' ? (ka[i] > kb[i] ? 1 : -1) : (ka[i] < kb[i] ? 1 : -1);
                }
                return 0;
              }
            }
            if (field === 'file_name_re') {
              const aHasValidRename = a.file_name_re && a.file_name_re !== '×' && !a.file_name_re.startsWith('×');
              const bHasValidRename = b.file_name_re && b.file_name_re !== '×' && !b.file_name_re.startsWith('×');

              // 有效重命名的项目排在前面
              if (aHasValidRename && !bHasValidRename) return -1;
              if (!aHasValidRename && bHasValidRename) return 1;

              // 对于有效重命名的项目，按重命名结果排序
              if (aHasValidRename && bHasValidRename) {
                // 同类型内，文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;

                let aValue, bValue;
                // 对于重命名列，优先使用episode_number进行数值排序（如果存在）
                if (a.episode_number !== undefined && b.episode_number !== undefined) {
                  // 确保进行数值比较
                  aValue = parseInt(a.episode_number, 10);
                  bValue = parseInt(b.episode_number, 10);

                  // 如果解析失败，回退到字符串比较
                  if (isNaN(aValue) || isNaN(bValue)) {
                    aValue = String(a.episode_number);
                    bValue = String(b.episode_number);
                  }
                } else {
                  // 否则使用智能排序：优先数值排序，其次日期排序，最后字符串排序
                  const aRename = a.file_name_re || '';
                  const bRename = b.file_name_re || '';
                  
                  // 尝试提取所有数字进行数值排序
                  const aNumbers = aRename.match(/\d+/g);
                  const bNumbers = bRename.match(/\d+/g);
                  
                  if (aNumbers && bNumbers && aNumbers.length > 0 && bNumbers.length > 0) {
                    // 如果都能提取到数字，进行数值比较
                    // 优先比较第一个数字，如果相同则比较后续数字
                    for (let i = 0; i < Math.max(aNumbers.length, bNumbers.length); i++) {
                      const aNum = parseInt(aNumbers[i] || '0', 10);
                      const bNum = parseInt(bNumbers[i] || '0', 10);
                      if (aNum !== bNum) {
                        aValue = aNum;
                        bValue = bNum;
                        break;
                      }
                    }
                    // 如果所有数字都相同，使用自然排序
                    if (aValue === undefined) {
                      aValue = aRename;
                      bValue = bRename;
                    }
                  } else {
                    // 否则使用自然排序（支持数值和日期的智能排序）
                    aValue = aRename;
                    bValue = bRename;
                  }
                }

                if (this.fileSelect.sortOrder === 'asc') {
                  // 字符串使用自然排序，数值直接比较
                  if (typeof aValue === 'string' && typeof bValue === 'string') {
                    return aValue.localeCompare(bValue, undefined, { numeric: true, sensitivity: 'base' });
                  }
                  return aValue > bValue ? 1 : -1;
                } else {
                  if (typeof aValue === 'string' && typeof bValue === 'string') {
                    return bValue.localeCompare(aValue, undefined, { numeric: true, sensitivity: 'base' });
                  }
                  return aValue < bValue ? 1 : -1;
                }
              }

              // 对于无效重命名的项目，按照特定优先级排序
              if (!aHasValidRename && !bHasValidRename) {
                // 定义无效重命名的优先级（数字越小优先级越高）
                const getInvalidRenamePriority = (item) => {
                  const renameResult = item.file_name_re || '×';
                  if (renameResult.includes('无法识别剧集编号')) return 1;
                  if (renameResult === '×') return 2;
                  return 3; // 其他无效重命名
                };

                const aPriority = getInvalidRenamePriority(a);
                const bPriority = getInvalidRenamePriority(b);

                // 如果优先级不同，按优先级排序
                if (aPriority !== bPriority) {
                  return aPriority - bPriority;
                }

                // 同一优先级内，文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;

                // 同一优先级且同一类型内，使用智能排序
                const ka = getFileSortKey(a), kb = getFileSortKey(b);
                for (let i = 0; i < ka.length; ++i) {
                  if (ka[i] !== kb[i]) return this.fileSelect.sortOrder === 'asc' ? (ka[i] > kb[i] ? 1 : -1) : (ka[i] < kb[i] ? 1 : -1);
                }
                return 0;
              }
              return 0;
            } else if (field === 'size') {
              // 文件夹始终在前
              if (a.dir && !b.dir) return -1;
              if (!a.dir && b.dir) return 1;

              // 文件夹按项目数量排序，文件按大小排序
              let aValue = a.dir ? (a.include_items || 0) : (a.size || 0);
              let bValue = b.dir ? (b.include_items || 0) : (b.size || 0);
              if (this.fileSelect.sortOrder === 'asc') {
                return aValue > bValue ? 1 : -1;
              } else {
                return aValue < bValue ? 1 : -1;
              }
            } else if (field === 'updated_at') {
              // 修改日期排序严格按照修改日期，不区分文件夹和文件
              let aValue = a.updated_at || 0;
              let bValue = b.updated_at || 0;
              if (this.fileSelect.sortOrder === 'asc') {
                return aValue > bValue ? 1 : -1;
              } else {
                return aValue < bValue ? 1 : -1;
              }
            }
          });
        },
        manualSortFileList(field, order) {
          this.fileSelect.fileList.sort((a, b) => {
            if (field === 'file_name') {
              // 检查当前模态框类型，选择起始文件模态框使用特殊排序逻辑
              const modalType = document.getElementById('fileSelectModal').getAttribute('data-modal-type');
              if (modalType === 'start-file') {
                // 选择起始文件模态框：按过滤状态和类型排序
                // 1. 检查过滤状态 - 包括没有file_name_re字段的情况
                const aFiltered = !a.file_name_re || a.file_name_re === '×' || a.file_name_re.startsWith('×');
                const bFiltered = !b.file_name_re || b.file_name_re === '×' || b.file_name_re.startsWith('×');

                // 无论升序还是降序，未被过滤的项目都排在前面，被过滤的项目排在后面
                if (!aFiltered && bFiltered) return -1;
                if (aFiltered && !bFiltered) return 1;

                // 2. 在同一过滤状态内，文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;

                // 使用全局文件排序函数
                const ka = getFileSortKey(a), kb = getFileSortKey(b);
                for (let i = 0; i < ka.length; ++i) {
                  if (ka[i] !== kb[i]) return order === 'asc' ? (ka[i] > kb[i] ? 1 : -1) : (ka[i] < kb[i] ? 1 : -1);
                }
                return 0;
              } else if (modalType === 'source' || modalType === 'target' || modalType === 'move') {
                // 选择文件夹的模态框（选择需转存的文件夹、选择保存到的文件夹、选择移动到的文件夹）
                // 文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;
                // 根据类型使用不同的排序键顺序
                const kaRaw = getFileSortKey(a), kbRaw = getFileSortKey(b);
                let ka, kb;
                if (a.dir && b.dir) {
                  // 文件夹：日期、上中下、拼音、更新时间（去掉期数/集数）
                  // [date_value, episode_value, segment_value, update_time, pinyin_sort_key]
                  // 调整为：[date_value, segment_value, pinyin_sort_key, update_time]
                  ka = [kaRaw[0], kaRaw[2], kaRaw[4], kaRaw[3]];
                  kb = [kbRaw[0], kbRaw[2], kbRaw[4], kbRaw[3]];
                } else {
                  // 文件：日期、期数、上中下、拼音、更新时间
                  // [date_value, episode_value, segment_value, update_time, pinyin_sort_key]
                  // 调整为：[date_value, episode_value, segment_value, pinyin_sort_key, update_time]
                  ka = [kaRaw[0], kaRaw[1], kaRaw[2], kaRaw[4], kaRaw[3]];
                  kb = [kbRaw[0], kbRaw[1], kbRaw[2], kbRaw[4], kbRaw[3]];
                }
                for (let i = 0; i < ka.length; ++i) {
                  if (ka[i] !== kb[i]) return order === 'asc' ? (ka[i] > kb[i] ? 1 : -1) : (ka[i] < kb[i] ? 1 : -1);
                }
                return 0;
              } else {
                // 其他模态框：文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;
                // 使用智能排序函数
                const ka = getFileSortKey(a), kb = getFileSortKey(b);
                for (let i = 0; i < ka.length; ++i) {
                  if (ka[i] !== kb[i]) return order === 'asc' ? (ka[i] > kb[i] ? 1 : -1) : (ka[i] < kb[i] ? 1 : -1);
                }
                return 0;
              }
            }
            if (field === 'file_name_re') {
              const aHasValidRename = a.file_name_re && a.file_name_re !== '×' && !a.file_name_re.startsWith('×');
              const bHasValidRename = b.file_name_re && b.file_name_re !== '×' && !b.file_name_re.startsWith('×');

              // 有效重命名的项目排在前面
              if (aHasValidRename && !bHasValidRename) return -1;
              if (!aHasValidRename && bHasValidRename) return 1;

              // 对于有效重命名的项目，按重命名结果排序
              if (aHasValidRename && bHasValidRename) {
                // 同类型内，文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;

                let aValue, bValue;
                // 对于重命名列，优先使用episode_number进行数值排序（如果存在）
                if (a.episode_number !== undefined && b.episode_number !== undefined) {
                  // 确保进行数值比较
                  aValue = parseInt(a.episode_number, 10);
                  bValue = parseInt(b.episode_number, 10);

                  // 如果解析失败，回退到字符串比较
                  if (isNaN(aValue) || isNaN(bValue)) {
                    aValue = String(a.episode_number);
                    bValue = String(b.episode_number);
                  }
                } else {
                  // 否则使用智能排序：优先数值排序，其次日期排序，最后字符串排序
                  const aRename = a.file_name_re || '';
                  const bRename = b.file_name_re || '';
                  
                  // 尝试提取所有数字进行数值排序
                  const aNumbers = aRename.match(/\d+/g);
                  const bNumbers = bRename.match(/\d+/g);
                  
                  if (aNumbers && bNumbers && aNumbers.length > 0 && bNumbers.length > 0) {
                    // 如果都能提取到数字，进行数值比较
                    // 优先比较第一个数字，如果相同则比较后续数字
                    for (let i = 0; i < Math.max(aNumbers.length, bNumbers.length); i++) {
                      const aNum = parseInt(aNumbers[i] || '0', 10);
                      const bNum = parseInt(bNumbers[i] || '0', 10);
                      if (aNum !== bNum) {
                        aValue = aNum;
                        bValue = bNum;
                        break;
                      }
                    }
                    // 如果所有数字都相同，使用自然排序
                    if (aValue === undefined) {
                      aValue = aRename;
                      bValue = bRename;
                    }
                  } else {
                    // 否则使用自然排序（支持数值和日期的智能排序）
                    aValue = aRename;
                    bValue = bRename;
                  }
                }

                if (order === 'asc') {
                  // 如果都是字符串，使用自然排序
                  if (typeof aValue === 'string' && typeof bValue === 'string') {
                    return aValue.localeCompare(bValue, undefined, { numeric: true, sensitivity: 'base' });
                  }
                  return aValue > bValue ? 1 : -1;
                } else {
                  // 如果都是字符串，使用自然排序
                  if (typeof aValue === 'string' && typeof bValue === 'string') {
                    return bValue.localeCompare(aValue, undefined, { numeric: true, sensitivity: 'base' });
                  }
                  return aValue < bValue ? 1 : -1;
                }
              }

              // 对于无效重命名的项目，按照特定优先级排序
              if (!aHasValidRename && !bHasValidRename) {
                // 定义无效重命名的优先级（数字越小优先级越高）
                const getInvalidRenamePriority = (item) => {
                  const renameResult = item.file_name_re || '×';
                  if (renameResult.includes('无法识别剧集编号')) return 1;
                  if (renameResult === '×') return 2;
                  return 3; // 其他无效重命名
                };

                const aPriority = getInvalidRenamePriority(a);
                const bPriority = getInvalidRenamePriority(b);

                // 如果优先级不同，按优先级排序
                if (aPriority !== bPriority) {
                  return aPriority - bPriority;
                }

                // 同一优先级内，文件夹排在文件前面
                if (a.dir && !b.dir) return -1;
                if (!a.dir && b.dir) return 1;

                // 同一优先级且同一类型内，使用智能排序
                const ka = getFileSortKey(a), kb = getFileSortKey(b);
                for (let i = 0; i < ka.length; ++i) {
                  if (ka[i] !== kb[i]) return order === 'asc' ? (ka[i] > kb[i] ? 1 : -1) : (ka[i] < kb[i] ? 1 : -1);
                }
                return 0;
              }
              return 0;
            } else if (field === 'size') {
              // 文件夹始终在前
              if (a.dir && !b.dir) return -1;
              if (!a.dir && b.dir) return 1;

              // 文件夹按项目数量排序，文件按大小排序
              let aValue = a.dir ? (a.include_items || 0) : (a.size || 0);
              let bValue = b.dir ? (b.include_items || 0) : (b.size || 0);
              if (order === 'asc') {
                return aValue > bValue ? 1 : -1;
              } else {
                return aValue < bValue ? 1 : -1;
              }
            } else if (field === 'updated_at') {
              // 修改日期排序严格按照修改日期，不区分文件夹和文件
              let aValue = a.updated_at || 0;
              let bValue = b.updated_at || 0;
              if (order === 'asc') {
                return aValue > bValue ? 1 : -1;
              } else {
                return aValue < bValue ? 1 : -1;
              }
            }
          });
        },
        validateNumberInput(event, field, max) {
          // 获取当前输入值
          let value = event.target.value;
          // 获取输入框的当前光标位置
          const cursorPosition = event.target.selectionStart;
          
          // 记录原始长度
          const originalLength = value.length;
          
          // 移除非数字字符
          const cleanValue = value.replace(/[^\d]/g, '');
          
          // 如果有非数字字符被移除
          if (cleanValue !== value) {
            // 计算移除了多少个字符
            const diff = originalLength - cleanValue.length;
            
            // 更新输入框的值
            event.target.value = cleanValue;
            
            // 调整光标位置（考虑到字符被移除）
            setTimeout(() => {
              event.target.setSelectionRange(Math.max(0, cursorPosition - diff), Math.max(0, cursorPosition - diff));
            }, 0);
          }
          
          // 确保不超过最大值
          if (cleanValue !== '' && parseInt(cleanValue) > max) {
            event.target.value = max.toString();
          }
          
          // 更新数据模型，如果为空则默认为0
          this.formData[field] = event.target.value === '' ? 0 : parseInt(event.target.value);
        },
        // 构建转存记录 API 请求参数（筛选条件与当前列表一致）
        buildHistoryApiParams(overrides = {}) {
          const params = {
            sort_by: this.historyParams.sortBy || "transfer_time",
            order: this.historyParams.order || "desc",
            page_size: parseInt(this.historyParams.page_size || 15),
            page: this.historyParams.page || 1,
            ...overrides
          };
          if (this.historyTaskSelected) {
            params.task_name = this.historyTaskSelected;
          }
          if (this.historyNameFilter) {
            params.keyword = this.historyNameFilter;
          }
          return params;
        },
        // 转存记录：无选中时各行悬停可删；有选中时仅在选中行显示删除按钮；移动端仅选中行显示
        showHistoryDeleteBtn(record) {
          const count = this.selectedRecords.length;
          if (this.isMobileDevice()) {
            return count > 0 && this.selectedRecords.includes(record.id);
          }
          if (count === 0) {
            return true;
          }
          return this.selectedRecords.includes(record.id);
        },
        // 全选当前筛选条件下的全部转存记录
        selectAllHistoryRecords() {
          const total = this.history.pagination ? this.history.pagination.total_records : 0;
          if (total === 0 || this.selectedRecords.length > 0) {
            return;
          }
          const params = this.buildHistoryApiParams({ ids_only: true });
          if (!this.prepareStatusFilterParams(params, false)) {
            return;
          }
          axios.get('/history_records', { params })
            .then(response => {
              if (response.data.success && response.data.data && response.data.data.ids) {
                this.selectedRecords = response.data.data.ids;
                this.historyTotalHover = false;
              } else {
                alert(response.data.message || '获取记录列表失败');
              }
            })
            .catch(error => {
              console.error('全选记录时出错:', error);
              alert('获取记录列表时出错: ' + (error.response?.data?.message || error.message));
            });
        },
        selectRecord(event, recordId) {
          // 获取当前记录的索引
          const currentIndex = this.filteredHistoryRecords.findIndex(record => record.id === recordId);
          if (currentIndex === -1) return;

          // 移动端：点击切换选中，支持多选
          if (this.isMobileDevice()) {
            if (this.selectedRecords.includes(recordId)) {
              this.selectedRecords = this.selectedRecords.filter(id => id !== recordId);
            } else {
              this.selectedRecords.push(recordId);
            }
            this.lastSelectedRecordIndex = this.selectedRecords.length > 0 ? currentIndex : -1;
            return;
          }
          
          // 如果是Shift+点击，选择范围
          if (event.shiftKey && this.selectedRecords.length > 0) {
            // 找出所有已选中记录的索引
            const selectedIndices = this.selectedRecords.map(id => 
              this.filteredHistoryRecords.findIndex(record => record.id === id)
            ).filter(index => index !== -1); // 过滤掉未找到的记录
            
            if (selectedIndices.length > 0) {
              // 找出已选中记录中最靠前的索引
              const earliestSelectedIndex = Math.min(...selectedIndices);
              // 确定最终的选择范围
              const startIndex = Math.min(earliestSelectedIndex, currentIndex);
              const endIndex = Math.max(earliestSelectedIndex, currentIndex);
              
              // 获取新的选择范围内所有记录的ID
              this.selectedRecords = this.filteredHistoryRecords
                .slice(startIndex, endIndex + 1)
                .map(record => record.id);
            } else {
              // 如果没有有效的选中记录（可能是由于列表刷新），则只选择当前记录
              this.selectedRecords = [recordId];
            }
          } 
          // 如果是Ctrl/Cmd+点击，切换单个记录选择状态
          else if (event.ctrlKey || event.metaKey) {
            if (this.selectedRecords.includes(recordId)) {
              this.selectedRecords = this.selectedRecords.filter(id => id !== recordId);
            } else {
              this.selectedRecords.push(recordId);
            }
          } 
          // 普通点击，清除当前选择并选择当前记录
          else {
            if (this.selectedRecords.length === 1 && this.selectedRecords.includes(recordId)) {
              this.selectedRecords = [];
            } else {
              this.selectedRecords = [recordId];
            }
          }
          
          // 更新最后选择的记录索引，只有在有选择记录时才更新
          if (this.selectedRecords.length > 0) {
            this.lastSelectedRecordIndex = currentIndex;
          } else {
            this.lastSelectedRecordIndex = -1;
          }
        },
        deleteSelectedRecords() {
          if (this.selectedRecords.length === 0) return;
          
          if (confirm(`确定要删除选中的 ${this.selectedRecords.length} 条记录吗？`)) {
            axios.post('/delete_history_records', {
              record_ids: this.selectedRecords
            })
            .then(response => {
              if (response.data.success) {
                this.showToast(response.data.message);
                // 重新加载记录
                this.loadHistoryRecords();
                // 清空选择
                this.selectedRecords = [];
                this.lastSelectedRecordIndex = -1;
                // 删除历史记录成功后，主动触发任务/日历刷新，确保任务列表的进度与统计热更新
                (async () => {
                  try {
                    const latestRes = await axios.get('/task_latest_info');
                    if (latestRes.data && latestRes.data.success) {
                      const latestFiles = latestRes.data.data.latest_files || {};
                      this.taskLatestFiles = latestFiles;
                      this.taskLatestRecords = latestRes.data.data.latest_records || {};
                      this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(latestFiles);
                      this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                    }
                  } catch (e) {}
                  try {
                    const tasksResponse = await axios.get('/api/calendar/tasks');
                    if (tasksResponse.data && tasksResponse.data.success) {
                      this.setCalendarTasks(tasksResponse.data.data.tasks);
                      this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                      const rawTypes = tasksResponse.data.data.content_types || [];
                      this.updateContentTypes(rawTypes);
                      this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                    }
                  } catch (e) {}
                  try {
                    await this.loadCalendarEpisodesLocal();
                    this.initializeCalendarDates();
                    await this.loadTodayUpdatesLocal();
                  } catch (e) {}
                })();
              } else {
                alert(response.data.message || '删除失败');
              }
            })
            .catch(error => {
              console.error('删除记录时出错:', error);
              alert('删除记录时出错: ' + (error.response?.data?.message || error.message));
            });
          }
        },
        deleteRecord(id, original_name) {
          // 检查是否有多条记录被选中
          if (this.selectedRecords.length > 1) {
            // 如果有多条记录被选中，调用批量删除方法
            if (confirm(`确定要删除选中的 ${this.selectedRecords.length} 条记录吗？`)) {
              axios.post('/delete_history_records', {
                record_ids: this.selectedRecords
              })
              .then(response => {
                if (response.data.success) {
                  this.showToast(`成功删除 ${this.selectedRecords.length} 条记录`);
                  // 重新加载记录
                  this.loadHistoryRecords();
                  // 清空选择
                  this.selectedRecords = [];
                  this.lastSelectedRecordIndex = -1;
                  // 批量删除历史记录成功后，触发任务/日历刷新
                  (async () => {
                    try {
                      const latestRes = await axios.get('/task_latest_info');
                      if (latestRes.data && latestRes.data.success) {
                        const latestFiles = latestRes.data.data.latest_files || {};
                        this.taskLatestFiles = latestFiles;
                        this.taskLatestRecords = latestRes.data.data.latest_records || {};
                        this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(latestFiles);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    try {
                      const tasksResponse = await axios.get('/api/calendar/tasks');
                      if (tasksResponse.data && tasksResponse.data.success) {
                        this.setCalendarTasks(tasksResponse.data.data.tasks);
                        this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                        const rawTypes = tasksResponse.data.data.content_types || [];
                        this.updateContentTypes(rawTypes);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    try {
                      await this.loadCalendarEpisodesLocal();
                      this.initializeCalendarDates();
                      await this.loadTodayUpdatesLocal();
                    } catch (e) {}
                  })();
                } else {
                  alert(response.data.message || '删除失败');
                }
              })
              .catch(error => {
                console.error('删除记录时出错:', error);
                alert('删除记录时出错: ' + (error.response?.data?.message || error.message));
              });
            }
          } else {
            // 单条记录删除
            if (confirm(`确定要删除此条记录吗？`)) {
              axios.post('/delete_history_record', {
                id: id
              })
              .then(response => {
                if (response.data.success) {
                  this.showToast('成功删除 1 条记录');
                  // 重新加载记录
                  this.loadHistoryRecords();
                  // 清空选择
                  this.selectedRecords = [];
                  this.lastSelectedRecordIndex = -1;
                  // 单条删除历史记录成功后，触发任务/日历刷新
                  (async () => {
                    try {
                      const latestRes = await axios.get('/task_latest_info');
                      if (latestRes.data && latestRes.data.success) {
                        const latestFiles = latestRes.data.data.latest_files || {};
                        this.taskLatestFiles = latestFiles;
                        this.taskLatestRecords = latestRes.data.data.latest_records || {};
                        this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(latestFiles);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    try {
                      const tasksResponse = await axios.get('/api/calendar/tasks');
                      if (tasksResponse.data && tasksResponse.data.success) {
                        this.setCalendarTasks(tasksResponse.data.data.tasks);
                        this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                        const rawTypes = tasksResponse.data.data.content_types || [];
                        this.updateContentTypes(rawTypes);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    try {
                      await this.loadCalendarEpisodesLocal();
                      this.initializeCalendarDates();
                      await this.loadTodayUpdatesLocal();
                    } catch (e) {}
                  })();
                } else {
                  alert(response.data.message || '删除失败');
                }
              })
              .catch(error => {
                console.error('删除记录时出错:', error);
                alert('删除记录时出错: ' + (error.response?.data?.message || error.message));
              });
            }
          }
        },
        // 点击页面其他区域时收起智能建议下拉（不清空搜索结果）
        handleDocClickHideSuggestions(event) {
          try {
            // 如果点击的是输入框、搜索按钮或下拉菜单本身，不关闭下拉菜单
            if (event.target.closest('.input-group input') ||
                event.target.closest('.resource-search-btn') ||
                event.target.closest('.btn-primary[type="button"]') ||
                event.target.closest('.dropdown-menu.task-suggestions') ||
                event.target.closest('.bi-search') ||
                // 点击发生在文件选择模态框内（包括右上角关闭按钮）时，不关闭下拉
                event.target.closest('#fileSelectModal')) {
              return;
            }
            this.smart_param.showSuggestions = false;
          } catch (e) {}
        },
        // 处理点击表格外区域的事件
        handleOutsideClick(event) {
          if (this.floatingActionsExpanded && !event.target.closest('.floating-action-buttons')) {
            this.floatingActionsExpanded = false;
          }
          // 如果当前不是历史记录页面或者没有选中的记录，则不处理
          if (this.activeTab !== 'history' || this.selectedRecords.length === 0) {
            return;
          }
          
          // 点击表格内保留选中；表格外（含分页、筛选区等）取消选中
          if (!event.target.closest('.table.selectable-records')) {
            this.selectedRecords = [];
            this.lastSelectedRecordIndex = -1;
          }
        },
        // 处理重命名编辑状态的外部点击事件
        handleRenameOutsideClick(event) {
          // 如果当前不是文件整理页面，则不处理
          if (this.activeTab !== 'filemanager') {
            return;
          }

          // 检查是否有文件正在编辑状态
          const editingFile = this.fileManager.fileList.find(file => file._editing);
          if (!editingFile) {
            return;
          }

          // 检查点击是否在重命名按钮上
          const renameButton = event.target.closest('.rename-record-btn');
          if (renameButton) {
            return; // 点击在重命名按钮上，不处理
          }

          // 点击在任何地方（包括输入框内），都保存重命名并关闭输入框
          this.saveRenameFile(editingFile);

          // 阻止事件继续传播，避免与其他点击事件处理器冲突
          event.stopPropagation();
        },
        // 保存路径模态框：无选中时各行显示删除链接；有选中时仅在选中行显示
        showFileSelectDeleteLinks(file) {
          if (!this.isSavepathSelectModal()) {
            return true;
          }
          const count = this.fileSelect.selectedFiles.length;
          if (count === 0) {
            return true;
          }
          return this.fileSelect.selectedFiles.includes(file.fid);
        },
        // 全选当前目录内的全部项目（含文件与文件夹）
        selectAllFileSelectItems() {
          if (!this.isSavepathSelectModal()) {
            return;
          }
          if (this.fileSelect.selectedFiles.length > 0 || !this.fileSelect.fileList || this.fileSelect.fileList.length === 0) {
            return;
          }
          this.fileSelect.selectedFiles = this.fileSelect.fileList.map(item => item.fid);
          this.fileSelectTotalHover = false;
        },
        // 处理文件选择模态框行点击
        handleFileSelectRowClick(file, event) {
          if (this.isSavepathSelectModal()) {
            if (this.isMobileDevice()) {
              if (file.dir) {
                const isSelected = this.fileSelect.selectedFiles.includes(file.fid);
                if (isSelected && this.fileSelect.selectedFiles.length === 1) {
                  this.navigateTo(file.fid, file.file_name);
                  return;
                }
                this.selectFileItemMobile(file);
                return;
              }
              this.selectFileItemMobile(file);
              return;
            }
            if (file.dir) {
              if (event.shiftKey || event.ctrlKey || event.metaKey) {
                this.selectFileItemForSavepath(event, file);
              } else {
                this.navigateTo(file.fid, file.file_name);
              }
              return;
            }
            this.selectFileItemForSavepath(event, file);
            return;
          }
          if (this.fileSelect.selectDir) {
            if (file.dir) {
              this.navigateTo(file.fid, file.file_name);
            } else {
              this.selectFileItem(event, file.fid);
            }
          } else {
            this.selectStartFid(file.fid);
          }
        },
        // 保存路径模态框：桌面端多选（含文件夹）
        selectFileItemForSavepath(event, file) {
          const currentIndex = this.fileSelect.fileList.findIndex(item => item.fid === file.fid);
          if (currentIndex === -1) return;

          if (event.shiftKey && this.fileSelect.selectedFiles.length > 0) {
            const selectedIndices = this.fileSelect.selectedFiles.map(id =>
              this.fileSelect.fileList.findIndex(item => item.fid === id)
            ).filter(index => index !== -1);

            if (selectedIndices.length > 0) {
              const earliestSelectedIndex = Math.min(...selectedIndices);
              const startIndex = Math.min(earliestSelectedIndex, currentIndex);
              const endIndex = Math.max(earliestSelectedIndex, currentIndex);
              this.fileSelect.selectedFiles = this.fileSelect.fileList
                .slice(startIndex, endIndex + 1)
                .map(item => item.fid);
            } else {
              this.fileSelect.selectedFiles = [file.fid];
            }
          } else if (event.ctrlKey || event.metaKey) {
            if (this.fileSelect.selectedFiles.includes(file.fid)) {
              this.fileSelect.selectedFiles = this.fileSelect.selectedFiles.filter(id => id !== file.fid);
            } else {
              this.fileSelect.selectedFiles.push(file.fid);
            }
          } else {
            if (this.fileSelect.selectedFiles.length === 1 && this.fileSelect.selectedFiles.includes(file.fid)) {
              this.fileSelect.selectedFiles = [];
            } else {
              this.fileSelect.selectedFiles = [file.fid];
            }
          }

          if (this.fileSelect.selectedFiles.length > 0) {
            this.fileSelect.lastSelectedFileIndex = currentIndex;
          } else {
            this.fileSelect.lastSelectedFileIndex = -1;
          }
          event.stopPropagation();
        },
        // 保存路径模态框：触摸端点击切换选中
        selectFileItemMobile(file) {
          const currentIndex = this.fileSelect.fileList.findIndex(item => item.fid === file.fid);
          if (currentIndex === -1) return;

          if (this.fileSelect.selectedFiles.includes(file.fid)) {
            this.fileSelect.selectedFiles = this.fileSelect.selectedFiles.filter(id => id !== file.fid);
          } else {
            this.fileSelect.selectedFiles.push(file.fid);
          }

          if (this.fileSelect.selectedFiles.length > 0) {
            this.fileSelect.lastSelectedFileIndex = currentIndex;
          } else {
            this.fileSelect.lastSelectedFileIndex = -1;
          }
        },
        selectFileItem(event, fileId) {
          // 如果是在预览模式或选择分享模式，不允许选择
          if (this.fileSelect.previewRegex || this.fileSelect.selectShare) return;
          
          // 获取当前文件的索引
          const currentIndex = this.fileSelect.fileList.findIndex(file => file.fid === fileId);
          if (currentIndex === -1) return;
          
          // 如果是Shift+点击，选择范围
          if (event.shiftKey && this.fileSelect.selectedFiles.length > 0) {
            // 找出所有已选中文件的索引
            const selectedIndices = this.fileSelect.selectedFiles.map(id => 
              this.fileSelect.fileList.findIndex(file => file.fid === id)
            ).filter(index => index !== -1); // 过滤掉未找到的文件
            
            if (selectedIndices.length > 0) {
              // 找出已选中文件中最靠前的索引
              const earliestSelectedIndex = Math.min(...selectedIndices);
              // 确定最终的选择范围
              const startIndex = Math.min(earliestSelectedIndex, currentIndex);
              const endIndex = Math.max(earliestSelectedIndex, currentIndex);
              
              // 获取范围内所有文件的ID（排除文件夹）
              this.fileSelect.selectedFiles = this.fileSelect.fileList
                .slice(startIndex, endIndex + 1)
                .filter(file => !file.dir) // 只选择文件，不选择文件夹
                .map(file => file.fid);
            } else {
              // 如果没有有效的选中文件（可能是由于列表刷新），则只选择当前文件
              const file = this.fileSelect.fileList[currentIndex];
              if (!file.dir) { // 不选择文件夹
                this.fileSelect.selectedFiles = [fileId];
              }
            }
          } 
          // 如果是Ctrl/Cmd+点击，切换单个文件选择状态
          else if (event.ctrlKey || event.metaKey) {
            const file = this.fileSelect.fileList[currentIndex];
            if (file.dir) return; // 不允许选择文件夹
            
            if (this.fileSelect.selectedFiles.includes(fileId)) {
              this.fileSelect.selectedFiles = this.fileSelect.selectedFiles.filter(id => id !== fileId);
            } else {
              this.fileSelect.selectedFiles.push(fileId);
            }
          } 
          // 普通点击，清除当前选择并选择当前文件
          else {
            const file = this.fileSelect.fileList[currentIndex];
            if (file.dir) return; // 不允许选择文件夹
            
            if (this.fileSelect.selectedFiles.length === 1 && this.fileSelect.selectedFiles.includes(fileId)) {
              this.fileSelect.selectedFiles = [];
            } else {
              this.fileSelect.selectedFiles = [fileId];
            }
          }
          
          // 更新最后选择的文件索引，只有在有选择文件时才更新
          if (this.fileSelect.selectedFiles.length > 0) {
            this.fileSelect.lastSelectedFileIndex = currentIndex;
          } else {
            this.fileSelect.lastSelectedFileIndex = -1;
          }
          
          // 阻止事件冒泡
          event.stopPropagation();
        },
        deleteSelectedFiles(clickedFid, clickedFname, isDir, deleteRecords = false) {
          // 如果是文件夹或者没有选中的文件，则按原来的方式删除单个文件
          if (isDir || this.fileSelect.selectedFiles.length === 0) {
            this.deleteFileForSelect(clickedFid, clickedFname, isDir, deleteRecords);
            return;
          }
          
          // 如果点击的文件不在选中列表中，也按原来的方式删除单个文件
          if (!this.fileSelect.selectedFiles.includes(clickedFid)) {
            this.deleteFileForSelect(clickedFid, clickedFname, isDir, deleteRecords);
            return;
          }
          
          // 多选删除
          const selectedCount = this.fileSelect.selectedFiles.length;
          
          // 根据选中数量和是否删除记录使用不同的确认提示
          let confirmMessage = '';
          if (deleteRecords) {
            confirmMessage = selectedCount === 1 
              ? `确定要删除此项目及其关联记录吗？` 
              : `确定要删除选中的 ${selectedCount} 个项目及其关联记录吗？`;
          } else {
            confirmMessage = selectedCount === 1 
              ? `确定要删除此项目吗？` 
              : `确定要删除选中的 ${selectedCount} 个项目吗？`;
          }
            
          if (confirm(confirmMessage)) {
            // 获取当前路径作为save_path参数
            let save_path = "";
            if (this.fileSelect && this.fileSelect.paths) {
              save_path = this.fileSelect.paths.map(item => item.name).join("/");
            }
            
            // 创建一个Promise数组来处理所有删除请求
            const deletePromises = this.fileSelect.selectedFiles.map(fid => {
              // 查找对应的文件对象，获取文件名
              const fileObj = this.fileSelect.fileList.find(file => file.fid === fid);
              const fileName = fileObj ? fileObj.file_name : '';

              return axios.post('/delete_file', { fid: fid, file_name: fileName, delete_records: deleteRecords, save_path: save_path })
                .then(response => {
                  return { fid: fid, success: response.data.code === 0, deleted_records: response.data.deleted_records || 0 };
                })
                .catch(error => {
                  return { fid: fid, success: false, deleted_records: 0 };
                });
            });
            
            // 等待所有删除请求完成
            Promise.all(deletePromises)
              .then(results => {
                // 统计成功和失败的数量
                const successCount = results.filter(r => r.success).length;
                const failCount = results.length - successCount;
                // 统计删除的记录数
                const totalDeletedRecords = results.reduce((sum, r) => sum + (r.deleted_records || 0), 0);
                
                // 从文件列表中移除成功删除的文件
                const successfullyDeletedFids = results.filter(r => r.success).map(r => r.fid);
                this.fileSelect.fileList = this.fileSelect.fileList.filter(item => !successfullyDeletedFids.includes(item.fid));
                
                // 清空选中文件列表
                this.fileSelect.selectedFiles = [];
                this.fileSelect.lastSelectedFileIndex = -1;
                
                // 显示结果
                if (failCount > 0) {
                  alert(`成功删除 ${successCount} 个项目，${failCount} 个项目删除失败`);
                } else {
                  // 根据是否删除记录显示不同的消息
                  if (deleteRecords) {
                    this.showToast(`成功删除 ${successCount} 个项目${totalDeletedRecords > 0 ? `及其关联的 ${totalDeletedRecords} 条记录` : ''}`);
                  } else {
                    this.showToast(`成功删除 ${successCount} 个项目`);
                  }
                }
                
                // 如果同时删除了记录，无论当前在哪个页面，都刷新历史记录
                if (deleteRecords) {
                  this.loadHistoryRecords();
                }
                // 批量删除：仅当删除了记录时再刷新任务/日历
                if (deleteRecords && totalDeletedRecords > 0) {
                  (async () => {
                    try {
                      const latestRes = await axios.get('/task_latest_info');
                      if (latestRes.data && latestRes.data.success) {
                        const latestFiles = latestRes.data.data.latest_files || {};
                        this.taskLatestFiles = latestFiles;
                        this.taskLatestRecords = latestRes.data.data.latest_records || {};
                        this.calendar.progressByTaskName = this.buildProgressByTaskNameFromLatestFiles(latestFiles);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    try {
                      const tasksResponse = await axios.get('/api/calendar/tasks');
                      if (tasksResponse.data && tasksResponse.data.success) {
                        this.setCalendarTasks(tasksResponse.data.data.tasks);
                        this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                        const rawTypes = tasksResponse.data.data.content_types || [];
                        this.updateContentTypes(rawTypes);
                        this.calendar.progressByShowName = this.buildProgressByShowNameFromTasks(this.calendar.tasks || [], this.calendar.progressByTaskName);
                      }
                    } catch (e) {}
                    try {
                      await this.loadCalendarEpisodesLocal();
                      this.initializeCalendarDates();
                      await this.loadTodayUpdatesLocal();
                    } catch (e) {}
                  })();
                }
              });
          }
        },
        handleModalOutsideClick(event) {
          // 如果当前不是文件选择模式或者没有选中的文件，则不处理
          if (this.fileSelect.previewRegex || this.fileSelect.selectShare || this.fileSelect.selectedFiles.length === 0) {
            return;
          }
          
          // 检查点击是否在表格内
          const tableElement = document.querySelector('#fileSelectModal .table');
          
          // 如果点击不在表格内，则清除选择
          if (tableElement && !tableElement.contains(event.target)) {
            this.fileSelect.selectedFiles = [];
            this.fileSelect.lastSelectedFileIndex = -1;
          }
        },
        preventTextSelection(event, isDir) {
          // 如果是文件夹，不阻止默认行为
          if (isDir) return;
          
          // 如果是Shift点击或Ctrl/Cmd点击，阻止文本选择
          if (event.shiftKey || event.ctrlKey || event.metaKey) {
            event.preventDefault();
          }
        },

        // 重置文件夹内容（删除所有文件和记录）
        async recheckTaskDestination(task) {
          const saved = this.transferTaskSnapshots.get(task);
          if (!saved?.key) return;
          const [taskName, taskSavePath] = JSON.parse(saved.key);
          if (this.isTaskTransferConfigChanged(task)) {
            this.showToast('任务路径或分类设置已修改，保存后自动重新判定');
            return;
          }
          if (!confirm('清除本次「未能识别影视信息」的结论，下次运行任务时重新判定？')) return;
          try {
            const response = await axios.post('/api/transfer_destination/recheck',
              { task_name: taskName, task_save_path: taskSavePath });
            if (!response.data?.success) {
              this.showToast(response.data?.message || '重新判定失败');
              return;
            }
            this.showToast('已清除旧结论，下次运行任务时会重新判定实际目录');
            await this.refreshTransferDestinations();
          } catch (error) {
            this.showToast('重新判定失败：' + (error.response?.data?.message || error.message));
          }
        },
        async resetFolderContent(task) {
          const params = await this.getTaskDestinationParams(task);
          if (!params) return;
          if (params.save_path === '/') {
            this.showToast('不能重置网盘根目录');
            return;
          }
          
          // 显示确认对话框
          if (confirm(`确定要重置实际转存目录「${params.save_path}」吗？这会删除目录中的文件和此任务的相关转存记录。`)) {
            // 显示加载状态
            this.modalLoading = true;
            
            // 调用后端API
            return axios.post('/reset_folder', params)
            .then(response => {
              if (response.data.success) {
                const fallback = `重置成功：删除了 ${response.data.deleted_files || 0} 个文件，${response.data.deleted_records || 0} 条记录`;
                this.showToast(response.data.message || fallback);
                void this.refreshTransferDestinations();
                // 重置成功后，主动热更新最近转存文件与任务元数据，避免等待 SSE 或轮询
                (async () => {
                  try {
                    const latestRes = await axios.get('/task_latest_info');
                    if (latestRes.data && latestRes.data.success) {
                      const latestFiles = latestRes.data.data.latest_files || {};
                      this.taskLatestFiles = latestFiles;
                      this.taskLatestRecords = latestRes.data.data.latest_records || {};
                    }
                  } catch (e) {}
                  // 重新加载任务元数据（海报与详细信息）
                  try { await this.loadTasklistMetadata(); } catch (e) {}
                })();
                // 如果当前是历史记录页面，刷新记录
                if (this.activeTab === 'history') {
                  this.loadHistoryRecords();
                }
              } else {
                alert(response.data.message || '重置文件夹失败');
              }
              this.modalLoading = false;
            })
            .catch(error => {
              console.error('重置文件夹出错:', error);
              alert('重置文件夹出错: ' + (error.response?.data?.message || error.message));
              this.modalLoading = false;
            });
          }
        },
        refreshPlexLibrary(index) {
          axios.post('/refresh_plex_library', { task_index: index })
            .then(response => {
              if (response.data.success) {
                this.showToast(response.data.message);
              } else {
                alert(response.data.message);
              }
            })
            .catch(error => {
              alert("刷新 Plex 媒体库失败: " + (error.response?.data?.message || error.message || "未知错误"));
            });
        },
        refreshAlistDirectory(index) {
          axios.post('/refresh_alist_directory', { task_index: index })
            .then(response => {
              if (response.data.success) {
                this.showToast(response.data.message);
              } else {
                alert(response.data.message);
              }
            })
            .catch(error => {
              alert("刷新 AList 目录失败: " + (error.response?.data?.message || error.message || "未知错误"));
            });
        },
        // 文件整理页面刷新Plex媒体库
        refreshFileManagerPlexLibrary() {
          // 获取当前目录路径
          const currentPath = this.getCurrentFolderPath();

          axios.post('/refresh_filemanager_plex_library', {
            folder_path: currentPath,
            account_index: this.fileManager.selectedAccountIndex
          })
            .then(response => {
              if (response.data.success) {
                this.showToast(response.data.message);
              } else {
                alert(response.data.message);
              }
            })
            .catch(error => {
              alert("刷新 Plex 媒体库失败: " + (error.response?.data?.message || error.message || "未知错误"));
            });
        },
        // 文件整理页面刷新AList目录
        refreshFileManagerAlistDirectory() {
          // 获取当前目录路径
          const currentPath = this.getCurrentFolderPath();

          axios.post('/refresh_filemanager_alist_directory', {
            folder_path: currentPath,
            account_index: this.fileManager.selectedAccountIndex
          })
            .then(response => {
              if (response.data.success) {
                this.showToast(response.data.message);
              } else {
                alert(response.data.message);
              }
            })
            .catch(error => {
              alert("刷新 AList 目录失败: " + (error.response?.data?.message || error.message || "未知错误"));
            });
        },
        // 获取当前文件夹路径（相对于夸克网盘根目录）
        getCurrentFolderPath() {
          if (this.fileManager.currentFolder === 'root') {
            return '/';  // 根目录返回 /，表示夸克网盘根目录
          }

          // 构建完整路径（相对于夸克网盘根目录）
          let path = '';
          for (const pathItem of this.fileManager.paths) {
            path += '/' + pathItem.name;
          }
          return path || '/';
        },
        filterByTaskName(taskName, event) {
          // 防止事件冒泡，避免触发行选择
          if (event) {
            event.stopPropagation();
          }
          
          // 如果当前已经筛选了该任务，则取消筛选
          if (this.historyTaskSelected === taskName) {
            this.historyTaskSelected = "";
          } else {
            // 设置任务筛选值
            this.historyTaskSelected = taskName;
          }
          
          // 重新加载记录
          this.loadHistoryRecords();
        },
        navigateToFolder(folderId, folderName) {
          this.clearFileManagerSelection();
          
          if (folderId === 'root') {
            // 回到根目录
            this.fileManager.paths = [];
          } else {
            // 查找是否已经在路径中
            const index = this.fileManager.paths.findIndex(path => path.fid === folderId);
            
            if (index !== -1) {
              // 如果已存在，截取到该位置
              this.fileManager.paths = this.fileManager.paths.slice(0, index + 1);
            } else {
              // 否则添加到路径
              this.fileManager.paths.push({
                fid: folderId,
                name: folderName
              });
            }
          }
          
          // 保存当前目录到localStorage（为每个账号单独保存）
          localStorage.setItem(`quarkAutoSave_fileManagerLastFolder_${this.fileManager.selectedAccountIndex}`, folderId);
          
          // 重置页码并加载新文件夹内容，不显示加载动画
          this.fileManager.currentPage = 1;
          this.loadFileListWithoutLoading(folderId);
        },
        // 清空文件整理页面的选中状态
        clearFileManagerSelection() {
          this.fileManager.selectedFiles = [];
          this.fileManager.selectedFilesInfo = {};
          this.fileManager.lastSelectedFileIndex = -1;
          this.fileManagerTotalHover = false;
        },
        // 构建文件列表 API 请求参数
        buildFileManagerApiParams(overrides = {}) {
          return {
            folder_id: this.fileManager.currentFolder || 'root',
            sort_by: this.fileManager.sortBy,
            order: this.fileManager.sortOrder,
            page_size: this.fileManager.pageSize,
            page: this.fileManager.currentPage,
            account_index: this.fileManager.selectedAccountIndex,
            ...overrides
          };
        },
        isCurrentFileManagerList(params) {
          const current = this.buildFileManagerApiParams();
          return Object.keys(current).every(key => current[key] === params[key]);
        },
        applyFileManagerList(data, params) {
          const manager = this.fileManager;
          manager.fileList = data.list;
          manager.total = data.total;
          manager.totalPages = Math.ceil(data.total / params.page_size);
          manager.paths = data.paths || [];
          manager.gotoPage = params.page;
          manager.listContext = params;
          manager.hasLoaded = true;
        },
        // 获取文件整理页面中项目的名称与类型（优先当前页，其次全选缓存）
        getFileManagerItemInfo(fid) {
          const fromList = this.fileManager.fileList.find(file => file.fid === fid);
          if (fromList) {
            return { file_name: fromList.file_name, dir: fromList.dir };
          }
          if (this.fileManager.selectedFilesInfo && this.fileManager.selectedFilesInfo[fid]) {
            return this.fileManager.selectedFilesInfo[fid];
          }
          return { file_name: '', dir: false };
        },
        // 将当前选中项转为可操作对象列表（合并当前页与全选缓存，支持跨页）
        getFileManagerSelectedItems() {
          return this.fileManager.selectedFiles.map(fid => {
            const fromList = this.fileManager.fileList.find(file => file.fid === fid);
            if (fromList) {
              return fromList;
            }
            const info = this.getFileManagerItemInfo(fid);
            return { fid, file_name: info.file_name, dir: info.dir };
          });
        },
        // 多选时在选中行显示重命名按钮；多选点击走批量命名预览，单选/未选仍为行内重命名
        showFileManagerRenameBtn(file) {
          if (this.isMobileDevice() && this.fileManager.selectedFiles.length === 0) {
            return false;
          }
          const count = this.fileManager.selectedFiles.length;
          if (count > 0) {
            return this.fileManager.selectedFiles.includes(file.fid);
          }
          return true;
        },
        // 多选/全选时：仅当选中项全部为压缩包时显示云解压
        showFileManagerExtractBtn(file) {
          if (this.isMobileDevice() && this.fileManager.selectedFiles.length === 0) {
            return false;
          }
          if (file.dir || !this.isArchiveFile(file.file_name)) {
            return false;
          }
          const count = this.fileManager.selectedFiles.length;
          if (count === 0) {
            return true;
          }
          if (!this.fileManager.selectedFiles.includes(file.fid)) {
            return false;
          }
          if (count === 1) {
            return true;
          }
          return this.fileManagerSelectionCanBatchExtract;
        },
        // 多选/全选时：移动支持批量，仅在选中行显示
        showFileManagerMoveBtn(file) {
          if (this.isMobileDevice() && this.fileManager.selectedFiles.length === 0) {
            return false;
          }
          const count = this.fileManager.selectedFiles.length;
          if (count === 0) {
            return true;
          }
          return this.fileManager.selectedFiles.includes(file.fid);
        },
        // 多选/全选时：删除支持批量，仅在选中行显示
        showFileManagerDeleteBtn(file) {
          return this.showFileManagerMoveBtn(file);
        },
        // 当前行是否有任意可显示的操作按钮
        showFileManagerActionBar(file) {
          return this.showFileManagerRenameBtn(file)
            || this.showFileManagerExtractBtn(file)
            || this.showFileManagerMoveBtn(file)
            || this.showFileManagerDeleteBtn(file);
        },
        // 全选当前目录内的全部项目（含文件与文件夹）
        selectAllFileManagerItems() {
          const total = this.fileManager.total || 0;
          if (total === 0 || this.fileManager.selectedFiles.length > 0) {
            return;
          }
          const params = this.buildFileManagerApiParams({
            page_size: total,
            page: 1
          });
          axios.get('/file_list', { params })
            .then(response => {
              if (response.data.success && response.data.data && response.data.data.list) {
                const list = response.data.data.list;
                this.fileManager.selectedFiles = list.map(item => item.fid);
                const info = {};
                list.forEach(item => {
                  info[item.fid] = { file_name: item.file_name, dir: item.dir };
                });
                this.fileManager.selectedFilesInfo = info;
                this.fileManagerTotalHover = false;
              } else {
                alert(response.data.message || '获取文件列表失败');
              }
            })
            .catch(error => {
              console.error('全选项目时出错:', error);
              alert('获取文件列表时出错: ' + (error.response?.data?.message || error.message));
            });
        },
        // 将当前页选中项同步到 selectedFilesInfo，便于跨页批量操作
        syncFileManagerSelectionInfo() {
          if (!this.fileManager.selectedFilesInfo) {
            this.fileManager.selectedFilesInfo = {};
          }
          this.fileManager.fileList.forEach(item => {
            if (this.fileManager.selectedFiles.includes(item.fid)) {
              this.fileManager.selectedFilesInfo[item.fid] = {
                file_name: item.file_name,
                dir: item.dir
              };
            }
          });
        },
        selectFileForManager(event, file) {
          const currentIndex = this.fileManager.fileList.indexOf(file);
          if (currentIndex === -1) return;

          // 如果是Shift+点击，选择范围（含文件与文件夹）
          if (event.shiftKey && this.fileManager.selectedFiles.length > 0) {
            const selectedIndices = this.fileManager.selectedFiles.map(id =>
              this.fileManager.fileList.findIndex(item => item.fid === id)
            ).filter(index => index !== -1);

            if (selectedIndices.length > 0) {
              const earliestSelectedIndex = Math.min(...selectedIndices);
              const startIndex = Math.min(earliestSelectedIndex, currentIndex);
              const endIndex = Math.max(earliestSelectedIndex, currentIndex);
              this.fileManager.selectedFiles = this.fileManager.fileList
                .slice(startIndex, endIndex + 1)
                .map(item => item.fid);
            } else {
              this.fileManager.selectedFiles = [file.fid];
            }
          }
          // 如果是Ctrl/Cmd+点击，切换单个项目选择状态
          else if (event.ctrlKey || event.metaKey) {
            if (this.fileManager.selectedFiles.includes(file.fid)) {
              this.fileManager.selectedFiles = this.fileManager.selectedFiles.filter(id => id !== file.fid);
            } else {
              this.fileManager.selectedFiles.push(file.fid);
            }
          }
          // 普通点击，清除当前选择并选择当前项目
          else {
            if (this.fileManager.selectedFiles.length === 1 && this.fileManager.selectedFiles.includes(file.fid)) {
              this.fileManager.selectedFiles = [];
            } else {
              this.fileManager.selectedFiles = [file.fid];
            }
          }

          this.syncFileManagerSelectionInfo();

          if (this.fileManager.selectedFiles.length > 0) {
            this.fileManager.lastSelectedFileIndex = currentIndex;
          } else {
            this.fileManager.lastSelectedFileIndex = -1;
            this.fileManager.selectedFilesInfo = {};
          }

          event.stopPropagation();
        },
        // 移动端：点击切换选中，支持多选
        selectFileForManagerMobile(file) {
          const currentIndex = this.fileManager.fileList.indexOf(file);
          if (currentIndex === -1) return;

          if (this.fileManager.selectedFiles.includes(file.fid)) {
            this.fileManager.selectedFiles = this.fileManager.selectedFiles.filter(id => id !== file.fid);
          } else {
            this.fileManager.selectedFiles.push(file.fid);
          }

          this.syncFileManagerSelectionInfo();

          if (this.fileManager.selectedFiles.length > 0) {
            this.fileManager.lastSelectedFileIndex = currentIndex;
          } else {
            this.fileManager.lastSelectedFileIndex = -1;
            this.fileManager.selectedFilesInfo = {};
          }
        },
        formatFileSize(fileSize) {
          const units = ['B', 'KB', 'MB', 'GB', 'TB'];
          let size = fileSize;
          let unitIndex = 0;
          while (size >= 1024 && unitIndex < units.length - 1) {
            size /= 1024;
            unitIndex++;
          }
          return `${size.toFixed(2)} ${units[unitIndex]}`;
        },
        // 原 Vue 2 size 过滤器（Vue 3 移除 filters，转为方法）
        formatSize(value) {
          if (!value) return "";
          const unitArr = ["B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB"];
          const srcsize = parseFloat(value);
          const index = srcsize ? Math.floor(Math.log(srcsize) / Math.log(1024)) : 0;
          const size = (srcsize / Math.pow(1024, index)).toFixed(1).replace(/\.?0+$/, "");
          return size + " " + unitArr[index];
        },
        formatDate(date) {
          // 将时间戳转换为年-月-日 时:分:秒格式
          const d = new Date(date);
          const year = d.getFullYear();
          const month = String(d.getMonth() + 1).padStart(2, '0');
          const day = String(d.getDate()).padStart(2, '0');
          const hours = String(d.getHours()).padStart(2, '0');
          const minutes = String(d.getMinutes()).padStart(2, '0');
          const seconds = String(d.getSeconds()).padStart(2, '0');
          return `${year}-${month}-${day} ${hours}:${minutes}:${seconds}`;
        },
        // 统一解析资源发布日期为时间戳
        parsePublishTs(raw, source = null, pansouSource = null) {
          if (!raw) return 0;
          const s = String(raw).trim();
          
          // 判断是否需要+8小时：
          // 1. 如果是PanSou的tg来源，需要+8小时
          // 2. 如果是CloudSaver来源，需要+8小时
          // 3. 其他来源都不+8小时
          const needAdd8Hours = (pansouSource && pansouSource.startsWith('tg:')) || 
                               (source === 'CloudSaver');
          
          // YYYY-MM-DD HH:mm:ss
          let m = /^\s*(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\s*$/.exec(s);
          if (m) {
            const [, y, mo, d, h, mi, se] = m;
            const date = new Date(Number(y), Number(mo) - 1, Number(d), Number(h), Number(mi), Number(se));
            if (needAdd8Hours) {
              date.setHours(date.getHours() + 8);
            }
            return date.getTime();
          }
          // YYYY-MM-DD
          m = /^\s*(\d{4})-(\d{2})-(\d{2})\s*$/.exec(s);
          if (m) {
            const [, y, mo, d] = m;
            const date = new Date(Number(y), Number(mo) - 1, Number(d), 0, 0, 0);
            if (needAdd8Hours) {
              date.setHours(date.getHours() + 8);
            }
            return date.getTime();
          }
          // ISO 回退
          const ts = Date.parse(s);
          if (isNaN(ts)) return 0;
          if (needAdd8Hours) {
            const date = new Date(ts);
            date.setHours(date.getHours() + 8);
            return date.getTime();
          }
          return ts;
        },
        // 规范化资源发布日期展示：将 ISO 格式（含 T/Z/偏移）转为 "YYYY-MM-DD HH:mm:ss"
        formatPublishDate(value, pansouSource = null, source = null) {
          if (!value) return '';
          const s = String(value).trim();
          
          // 已是标准格式则直接返回
          if (/^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}$/.test(s)) return s;
          
          // 优先匹配 ISO 主体部分
          const m = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})/.exec(s);
          if (m) {
            const [, y, mo, d, h, mi, se] = m;
            // 判断是否需要+8小时：
            // 1. 如果是PanSou的tg来源，需要+8小时
            // 2. 如果是CloudSaver来源，需要+8小时
            // 3. 其他来源都不+8小时
            const needAdd8Hours = (pansouSource && pansouSource.startsWith('tg:')) || 
                                 (source === 'CloudSaver');
            
            if (needAdd8Hours) {
              // 创建Date对象并加上8小时
              const date = new Date(Number(y), Number(mo) - 1, Number(d), Number(h), Number(mi), Number(se));
              date.setHours(date.getHours() + 8);
              return date.getFullYear() + '-' + 
                     String(date.getMonth() + 1).padStart(2, '0') + '-' + 
                     String(date.getDate()).padStart(2, '0') + ' ' + 
                     String(date.getHours()).padStart(2, '0') + ':' + 
                     String(date.getMinutes()).padStart(2, '0') + ':' + 
                     String(date.getSeconds()).padStart(2, '0');
            }
            return `${y}-${mo}-${d} ${h}:${mi}:${se}`;
          }
          
          // 回退：简单替换T为空格并去除尾部Z/时区偏移
          let out = s.replace('T', ' ');
          out = out.replace(/Z$/i, '');
          out = out.replace(/([+-]\d{2}:?\d{2})$/i, '');
          
          // 判断是否需要+8小时
          const needAdd8Hours = (pansouSource && pansouSource.startsWith('tg:')) || 
                               (source === 'CloudSaver');
          
          if (needAdd8Hours) {
            try {
              const date = new Date(out);
              if (!isNaN(date.getTime())) {
                date.setHours(date.getHours() + 8);
                return date.getFullYear() + '-' + 
                       String(date.getMonth() + 1).padStart(2, '0') + '-' + 
                       String(date.getDate()).padStart(2, '0') + ' ' + 
                       String(date.getHours()).padStart(2, '0') + ':' + 
                       String(date.getMinutes()).padStart(2, '0') + ':' + 
                       String(date.getSeconds()).padStart(2, '0');
              }
            } catch (e) {
              // 如果转换失败，返回原始处理结果
            }
          }
          
          return out;
        },
        changeFolderPage(page) {
          if (page < 1) page = 1;
          if (page > this.fileManager.totalPages) page = this.fileManager.totalPages;
          
          // 更新当前页码
          this.fileManager.currentPage = page;
          this.fileManager.gotoPage = page;
          
          // 使用不显示加载动画的方式加载文件列表
          this.loadFileListWithoutLoading(this.fileManager.currentFolder);
        },
        getVisibleFolderPageNumbers() {
          const current = parseInt(this.fileManager.currentPage) || 1;
          const total = parseInt(this.fileManager.totalPages) || 1;
          // 根据屏幕宽度动态调整显示的页码数：移动端显示较少页码，桌面端显示较多页码
          const isMobile = window.innerWidth <= 768;
          const delta = isMobile ? 1 : 2; // 移动端左右各显示1个页码，桌面端左右各显示2个页码
          
          // 处理特殊情况
          if (total <= 1) return [];
          
          let range = [];
          
          // 移动端简化逻辑：只显示当前页附近的少数页码
          if (isMobile) {
            // 移动端：最多显示4个中间页码按钮（不包括第1页和最后1页），总共5个页码
            if (current <= 4) {
              // 当前页在前面时，显示 1, 2, 3, 4
              for (let i = 2; i <= Math.min(4, total - 1); i++) {
                range.push(i);
              }
            } else if (current >= total - 3) {
              // 当前页在后面时，显示倒数几页
              for (let i = Math.max(2, total - 3); i <= total - 1; i++) {
                range.push(i);
              }
            } else {
              // 当前页在中间时，显示当前页前后各1页，总共3个中间页码
              range.push(current - 1);
              range.push(current);
              range.push(current + 1);
            }
          } else {
            // 桌面端保持原有逻辑
            let rangeStart = Math.max(2, current - delta);
            let rangeEnd = Math.min(total - 1, current + delta);
            
            // 调整范围，确保显示足够的页码
            if (rangeEnd - rangeStart < delta * 2) {
              if (current - rangeStart < delta) {
                // 当前页靠近开始，扩展结束范围
                rangeEnd = Math.min(total - 1, rangeStart + delta * 2);
              } else {
                // 当前页靠近结束，扩展开始范围
                rangeStart = Math.max(2, rangeEnd - delta * 2);
              }
            }
            
            // 生成页码数组
            for (let i = rangeStart; i <= rangeEnd; i++) {
              range.push(i);
            }
          }
          
          return range;
        },
        isFilenameTruncated(file_name, index, field) {
          if (!this.fileManager.fileList[index]) return false;
          
          // 确保文本是字符串类型
          const str = String(file_name || '');
          
          // 先检查文本是否有足够长度，太短的文本肯定不需要展开
          if (str.length <= 20) return false;
          
          // 从文件的_isOverflowing属性中获取溢出状态
          const file = this.fileManager.fileList[index];
          
          // 如果已经展开了，那么我们认为它可能是需要截断的
          if (file._expanded) {
            return true;
          }
          
          return file._isOverflowing && file._isOverflowing[field];
        },
        toggleExpandFilename(file) {
          // 切换展开状态
          file['_expanded'] = !file._expanded;
          
          // 在下一个DOM更新周期中强制重新检测溢出状态
          this.$nextTick(() => {
            // 确保_isOverflowing属性存在
            if (!file._isOverflowing) {
              file['_isOverflowing'] = {};
            }
            
            // 在收起状态下，通过设置为true确保展开按钮依然可见
            if (!file._expanded) {
              file._isOverflowing['file_name'] = true;
            }
          });
          
          // 确保视图更新
          this.$forceUpdate();
        },
        previewAndRename() {
          // 显示文件整理页面的命名预览模态框
          this.showFileManagerNamingPreview();
        },
        
        showFileManagerNamingPreview(folderId) {
          // 显示文件整理页面的命名预览模态框（区别于任务配置的命名预览）
          this.fileSelect.selectShare = false;
          this.fileSelect.selectDir = true;
          this.fileSelect.previewRegex = true;
          this.fileSelect.fileList = [];
          this.fileSelect.paths = [];
          this.fileSelect.error = undefined;
          this.fileSelect.selectedFiles = [];
          // 预览默认按重命名列降序（与任务列表一致）
          this.fileSelect.sortBy = "file_name_re";
          this.fileSelect.sortOrder = "desc";
          // 展示当前文件夹的文件
          const isInitialOpen = !folderId;
          if (isInitialOpen) {
            // 首次打开：从文件整理页当前目录开始
            this.fileSelect.previewFolderId = this.fileManager.currentFolder;
            this.fileSelect.renameScopeFileIds = this.fileManager.selectedFiles.length > 0
              ? [...this.fileManager.selectedFiles]
              : null;
          } else {
            this.fileSelect.previewFolderId = folderId;
          }
          const currentFolderId = this.fileSelect.previewFolderId;
          const renameScopeFileIds = this.fileSelect.renameScopeFileIds;
          // 模拟一个任务，用于预览
          const previewTask = {
            pattern: this.fileManager.pattern,
            replace: this.fileManager.replace,
            sequence_start: this.fileManager.sequence_start,
            use_sequence_naming: this.fileManager.use_sequence_naming,
            use_episode_naming: this.fileManager.use_episode_naming,
            filterwords: this.fileManager.filterwords
          };
          // 存储临时任务索引
          this.fileSelect.index = -1; // 使用-1表示这是文件管理器的预览
          // 设置模态框标题类型
          this.setFileSelectModalType('preview-filemanager');
          // 显示模态框
          if (isInitialOpen) $('#fileSelectModal').modal('toggle'); // 仅首次打开时toggle
          // 获取文件列表并处理重命名预览
          this.modalLoading = true;
          // 获取重命名预览结果
          axios.get('/preview_rename', {
            params: {
              folder_id: currentFolderId,
              pattern: this.fileManager.pattern,
              replace: this.fileManager.replace,
              sequence_start: this.fileManager.sequence_start,
              naming_mode: this.fileManager.use_sequence_naming ? 'sequence' : (this.fileManager.use_episode_naming ? 'episode' : 'regex'),
              include_folders: this.fileManager.include_folders,
              filterwords: this.fileManager.filterwords,
              // 添加页面大小参数，获取所有文件
              page_size: 99999,
              // 添加账号索引参数，使用文件整理页面选中的账号
              account_index: this.fileManager.selectedAccountIndex,
              // 仅处理选中的项目
              ...(renameScopeFileIds ? { file_ids: renameScopeFileIds.join(',') } : {})
            }
          })
          .then(response => {
            if (response.data.success) {
              // 处理预览结果
              const previewData = response.data.data || [];
              
              // 获取当前文件夹信息，包括路径
              axios.get('/file_list', {
                params: {
                  folder_id: currentFolderId,
                  sort_by: this.fileSelect.sortBy,
                  order: this.fileSelect.sortOrder,
                  // 使用一个较大的值以获取全部文件，不使用分页
                  page_size: 99999,
                  page: 1,
                  // 同时添加文件夹包含参数
                  include_folders: this.fileManager.include_folders,
                  // 添加账号索引参数，使用文件整理页面选中的账号
                  account_index: this.fileManager.selectedAccountIndex,
                  // 强制刷新缓存
                  force_refresh: true
                }
              })
              .then(listResponse => {
                if (listResponse.data.success) {
                  // 获取文件列表和路径
                  let fileList = listResponse.data.data.list;
                  this.fileSelect.paths = listResponse.data.data.paths || [];

                  // 若限定为选中项目，预览列表仅显示这些项目
                  if (renameScopeFileIds) {
                    const scopeIdSet = new Set(renameScopeFileIds);
                    fileList = fileList.filter(file => scopeIdSet.has(file.fid));
                  }
                  
                  // 将重命名结果添加到文件列表
                  fileList.forEach(file => {
                    // 尝试通过ID匹配预览结果
                    let previewItem = previewData.find(item => item.file_id === file.fid);
                    
                    // 如果通过ID没有匹配到，尝试通过文件名匹配
                    if (!previewItem) {
                      previewItem = previewData.find(item => 
                        item.original_name === file.file_name && 
                        (!item.file_id || item.file_id === file.fid)
                      );
                    }
                    
                    if (previewItem) {
                      // 设置重命名字段
                      file.file_name_re = previewItem.new_name;
                      // 设置集数字段用于排序
                      file.episode_number = previewItem.episode_number;
                    } else {
                      file.file_name_re = null;
                      file.episode_number = undefined;
                    }
                  });
                  
                  // 更新文件列表
                  this.fileSelect.fileList = fileList;
                  
                  // 按照重命名结果排序，使用统一的排序逻辑
                  if (this.fileSelect.sortBy === 'file_name_re') {
                    this.manualSortFileList('file_name_re', this.fileSelect.sortOrder);
                  }
                } else {
                  this.fileSelect.error = listResponse.data.message || '获取文件列表失败';
                }
                this.modalLoading = false;
                
                // 检查滚动条
                this.$nextTick(() => {
                  this.checkPreviewScrollbar();
                });
              })
              .catch(error => {
                console.error('获取文件列表失败:', error);
                this.fileSelect.error = '获取文件列表失败，请稍后再试';
                this.modalLoading = false;
              });
            } else {
              this.fileSelect.error = response.data.message || '获取预览失败';
              this.modalLoading = false;
            }
            // 判断当前目录下是否还有可撤销的rename记录
            axios.get('/api/has_rename_record', {
              params: { save_path: currentFolderId }
            }).then(resp => {
              this.fileSelect.canUndoRename = !!(resp.data && resp.data.has_rename);
            }).catch(() => {
              this.fileSelect.canUndoRename = false;
            });
          })
          .catch(error => {
            console.error('获取预览失败:', error);
            this.fileSelect.error = '获取预览失败，请稍后再试';
            this.modalLoading = false;
          });
        },
        // showBatchRenameModal方法已删除，功能已整合到showFileManagerNamingPreview中
        // confirmBatchRename方法已删除，功能已整合到applyPreviewRename中
        deleteFile(file) {
          if (confirm(`确定要删除${file.dir ? '文件夹' : '文件'} "${file.file_name}" 吗？`)) {
            // 获取当前路径作为save_path参数
            let save_path = "";
            if (this.fileManager && this.fileManager.paths) {
              save_path = this.fileManager.paths.map(item => item.name).join("/");
            }
            
            axios.post('/delete_file', {
              fid: file.fid,
              file_name: file.file_name,
              delete_records: false,
              save_path: save_path,
              account_index: this.fileManager.selectedAccountIndex
            })
              .then(response => {
                if (response.data.code === 0) {
                  this.showToast('成功删除 1 个项目');
                  // 刷新文件列表以确保缓存同步
                  this.refreshCurrentFolderCache();
                  // 如果命名预览模态框是打开的，也要刷新它
                  if ($('#fileSelectModal').hasClass('show')) {
                    this.showFileManagerNamingPreview(this.fileSelect.previewFolderId || this.fileManager.currentFolder);
                  }
                } else {
                  alert(response.data.message || '删除失败');
                }
              })
              .catch(error => {
                console.error('删除文件失败:', error);
                alert('删除文件失败');
              });
          }
        },
        // 开始重命名文件
        startRenameFile(file) {
          // 多选时打开命名预览，仅处理选中项目
          if (this.fileManager.selectedFiles.length > 1 && this.fileManager.selectedFiles.includes(file.fid)) {
            this.previewAndRename();
            return;
          }
          // 设置编辑状态
          file['_editing'] = true;
          file['_editingName'] = file.file_name;

          // 下一个tick后聚焦输入框并全选文本
          this.$nextTick(() => {
            const input = this.$refs['renameInput_' + file.fid];
            if (input) {
              input.focus();
              input.select();
            }
          });
        },
        // 开始移动文件或文件夹
        startMoveFile(file) {
          // 设置移动模式相关参数
          this.fileSelect.moveMode = true;
          this.fileSelect.moveFileIds = this.fileManager.selectedFiles.length > 0 && this.fileManager.selectedFiles.includes(file.fid)
            ? this.fileManager.selectedFiles
            : [file.fid];
          this.fileSelect.selectShare = false;
          this.fileSelect.selectDir = true;
          this.fileSelect.previewRegex = false;
          this.fileSelect.error = undefined;
          this.fileSelect.fileList = [];
          this.fileSelect.paths = [];
          this.fileSelect.index = -1;

          // 重置排序状态为默认值 - 选择移动目标文件夹模态框默认修改时间倒序
          this.fileSelect.sortBy = "updated_at";
          this.fileSelect.sortOrder = "desc";

          // 设置模态框类型为move（移动目标文件夹）
          this.setFileSelectModalType('move');

          $('#fileSelectModal').modal('show');

          // 加载根目录
          this.getSavepathDetail(0);
        },
        // 判断是否为压缩文件
        isArchiveFile(fileName) {
          return isArchiveFile(fileName);
        },
        // 开始云解压文件（支持多选：选中多个压缩文件时，点击任意一个的云解压按钮将解压全部选中的压缩包）
        startExtractFile(file) {
          // 如果是文件夹，不允许解压
          if (file.dir) {
            this.showToast('暂不支持解压文件夹');
            return;
          }

          // 检查是否为压缩文件
          if (!this.isArchiveFile(file.file_name)) {
            this.showToast('该文件不是压缩文件');
            return;
          }

          // 确定待解压文件列表：若当前行在选中列表中，则解压全部选中的压缩包（含跨页全选）
          let filesToExtract = [file];
          if (this.fileManager.selectedFiles.length > 0 && this.fileManager.selectedFiles.includes(file.fid)) {
            const selectedArchives = this.getFileManagerSelectedItems().filter(
              item => !item.dir && this.isArchiveFile(item.file_name)
            );
            if (selectedArchives.length > 0) {
              filesToExtract = selectedArchives;
            }
          }

          // 设置解压文件信息
          this.fileManager.extract.file = filesToExtract[0];
          this.fileManager.extract.files = filesToExtract;
          this.fileManager.extract.targetFolderId = null; // 默认解压到压缩文件所在文件夹
          this.fileManager.extract.targetFolderPath = ''; // 重置路径显示

          // 打开云解压模态框
          $('#extractFileModal').modal('show');
        },
        // 保存解压模式到localStorage
        saveExtractMode() {
          try {
            localStorage.setItem('quarkAutoSave_extractMode', this.fileManager.extract.extractMode);
          } catch (e) {
            console.error('保存解压模式失败:', e);
          }
        },
        // 获取当前文件夹路径（用于显示）
        getCurrentFolderPath() {
          if (this.fileManager.extract.targetFolderPath) {
            return this.fileManager.extract.targetFolderPath;
          }
          if (this.fileManager.paths && this.fileManager.paths.length > 0) {
            return this.fileManager.paths.map(p => p.name).join('/');
          }
          return '根目录';
        },
        // 显示选择解压目标文件夹模态框
        showSelectExtractFolderModal() {
          // 设置选择解压目标文件夹模式
          this.fileManager.extract.selectExtractFolderMode = true;
          this.fileSelect.selectShare = false;
          this.fileSelect.selectDir = true;
          this.fileSelect.previewRegex = false;
          this.fileSelect.error = undefined;
          this.fileSelect.fileList = [];
          this.fileSelect.paths = [];
          this.fileSelect.index = -1;
          this.fileSelect.moveMode = false;
          this.fileSelect.moveFileIds = [];

          // 重置排序状态为默认值
          this.fileSelect.sortBy = "updated_at";
          this.fileSelect.sortOrder = "desc";

          // 设置模态框类型为extract-target（解压目标文件夹）
          this.setFileSelectModalType('extract-target');

          // 从云解压模态框打开时，提高文件选择模态框的 z-index，使其显示在云解压之上
          const extractFileModal = document.getElementById('extractFileModal');
          const fileSelectModal = document.getElementById('fileSelectModal');
          if (extractFileModal && extractFileModal.classList.contains('show')) {
            fileSelectModal.style.zIndex = '1060';
            setTimeout(() => {
              const backdrop = document.querySelector('.modal-backdrop:last-child');
              if (backdrop) {
                backdrop.style.zIndex = '1055';
              }
            }, 50);
          }

          // 如果之前有选择过解压位置，打开到那个位置
          let targetFolderId = this.fileManager.extract.targetFolderId || this.fileManager.currentFolder || "0";
          if (targetFolderId === 'root') targetFolderId = '0';
          $('#fileSelectModal').modal('show');
          this.getSavepathDetail(targetFolderId);
        },
        // 执行云解压（支持批量，按相同设置依次解压每个选中的压缩包）
        async performExtract(navigateToTarget) {
          const files = this.fileManager.extract.files && this.fileManager.extract.files.length > 0
            ? this.fileManager.extract.files
            : (this.fileManager.extract.file ? [this.fileManager.extract.file] : []);

          if (files.length === 0) {
            this.showToast('未选择要解压的文件');
            return;
          }

          const extractMode = this.fileManager.extract.extractMode;
          let targetFolderId = this.fileManager.extract.targetFolderId || this.fileManager.currentFolder || "0";
          if (targetFolderId === 'root') targetFolderId = '0';

          // 关闭云解压模态框
          $('#extractFileModal').modal('hide');

          const total = files.length;
          this.showToast(total > 1 ? `正在解压 ${total} 个压缩包，请稍候` : '正在解压，请稍候');

          let successCount = 0;
          let failCount = 0;
          let lastFailMessage = '';
          let anySuggestClient = false;

          for (const file of files) {
            try {
              const response = await axios.post('/extract_file', {
                file_id: file.fid,
                file_name: file.file_name,
                extract_mode: extractMode,
                target_folder_id: targetFolderId,
                account_index: this.fileManager.selectedAccountIndex
              });
              if (response.data.success) {
                successCount++;
              } else {
                failCount++;
                lastFailMessage = response.data.message || '解压失败';
                if (response.data.suggest_client) anySuggestClient = true;
                console.error('解压失败:', file.file_name, lastFailMessage);
              }
            } catch (error) {
              failCount++;
              lastFailMessage = error.response?.data?.message || error.message || '网络或服务器异常';
              console.error('解压文件失败:', file.file_name, error);
            }
          }

          // 判断是否为文件大小限制导致的失败（统一友好显示，不展示原始错误码）
          const isFileSizeError = anySuggestClient || /大小|超限|超过|限制|过大|size|limit|exceed/i.test(lastFailMessage || '');
          const fileSizeFailMsg = '文件大小超过限制，请使用夸克客户端解压';

          if (failCount === 0) {
            this.showToast(total > 1 ? `成功解压 ${successCount} 个压缩包` : '解压成功');
          } else if (successCount > 0) {
            let msg = `成功 ${successCount} 个，失败 ${failCount} 个`;
            msg += isFileSizeError ? `：${fileSizeFailMsg}` : (lastFailMessage ? `：${lastFailMessage}` : '');
            this.showToast(msg);
          } else {
            let msg = isFileSizeError ? fileSizeFailMsg : (lastFailMessage || '解压失败');
            this.showToast(msg);
          }

          // 延迟刷新以确保后端处理完成
          setTimeout(() => {
            if (navigateToTarget) {
              const navId = targetFolderId === '0' ? 'root' : targetFolderId;
              this.navigateToFolder(navId, '');
            }
            this.refreshCurrentFolderCache();
          }, 500);
        },
        // 保存重命名
        saveRenameFile(file) {
          if (!file._editing) return;

          const newName = file._editingName.trim();

          // 如果名称没有变化，直接取消编辑
          if (newName === file.file_name) {
            this.cancelRenameFile(file);
            return;
          }

          // 如果新名称为空，提示错误并恢复原始文件名，然后退出编辑状态
          if (!newName) {
            this.showToast('文件名不能为空');
            // 恢复原始文件名并退出编辑状态
            this.cancelRenameFile(file);
            return;
          }

          // 调用重命名API
          axios.post('/batch_rename', {
            files: [{
              file_id: file.fid,
              new_name: newName,
              old_name: file.file_name
            }],
            account_index: this.fileManager.selectedAccountIndex
          })
            .then(response => {
              if (response.data.success) {
                // 更新文件名
                file.file_name = newName;
                // 文件名变化后清除排序键缓存，避免后续重排使用旧键
                _fileSortKeyCache.delete(file);
                this.showToast('重命名成功');
                // 刷新文件列表以确保缓存同步
                this.refreshCurrentFolderCache();
                // 如果命名预览模态框是打开的，也要刷新它
                if ($('#fileSelectModal').hasClass('show')) {
                  this.showFileManagerNamingPreview(this.fileSelect.previewFolderId || this.fileManager.currentFolder);
                }
              } else {
                this.showToast(response.data.message || '重命名失败');
              }
            })
            .catch(error => {
              console.error('重命名文件失败:', error);
              this.showToast('重命名文件失败');
            })
            .finally(() => {
              // 无论成功失败都退出编辑状态
              this.cancelRenameFile(file);
            });
        },
        // 取消重命名
        cancelRenameFile(file) {
          file['_editing'] = false;
          file['_editingName'] = '';
        },
        // 处理文件行点击事件
        handleFileRowClick(file, event) {
          // 如果文件正在编辑状态，不处理点击事件
          if (file._editing) {
            return;
          }

          // 检查是否有任何文件正在编辑状态
          const editingFile = this.fileManager.fileList.find(f => f._editing);
          if (editingFile) {
            // 如果有其他文件正在编辑，先保存编辑状态
            this.saveRenameFile(editingFile);
            return;
          }

          // 移动端：单击选中/取消；文件夹已单独选中时再次点击则进入
          if (this.isMobileDevice()) {
            if (file.dir) {
              const isSelected = this.fileManager.selectedFiles.includes(file.fid);
              // 仅当前文件夹被单独选中时，再次点击视为进入（无需快速连点，避免触发系统缩放）
              if (isSelected && this.fileManager.selectedFiles.length === 1) {
                this.navigateToFolder(file.fid, file.file_name);
                return;
              }
              this.selectFileForManagerMobile(file);
              return;
            }
            this.selectFileForManagerMobile(file);
            return;
          }

          // 文件夹：普通点击进入，Ctrl/Shift/Cmd+点击多选
          if (file.dir) {
            if (event.shiftKey || event.ctrlKey || event.metaKey) {
              this.selectFileForManager(event, file);
            } else {
              this.navigateToFolder(file.fid, file.file_name);
            }
            return;
          }
          this.selectFileForManager(event, file);
        },
        sortFiles(field) {
          if (this.fileManager.sortBy === field) {
            // 如果已经按此字段排序，则切换排序方向
            this.fileManager.sortOrder = this.fileManager.sortOrder === 'asc' ? 'desc' : 'asc';
          } else {
            // 否则切换排序字段，并设置默认排序方向
            this.fileManager.sortBy = field;
            // 文件名默认按字母升序，日期和大小默认按降序
            this.fileManager.sortOrder = field === 'file_name' ? 'asc' : 'desc';
          }

          // 保存排序设置到localStorage
          const sortSettings = {
            sortBy: this.fileManager.sortBy,
            sortOrder: this.fileManager.sortOrder
          };
          localStorage.setItem('quarkAutoSave_fileManagerSort', JSON.stringify(sortSettings));

          // 使用不显示加载动画的方式加载文件列表
          this.loadFileListWithoutLoading(this.fileManager.currentFolder);
        },
        changeFileManagerPageSize(size) {
          localStorage.setItem('quarkAutoSave_fileManagerPageSize', size.toString());
          if (size === 'auto') {
            this.applyFileManagerAutoPageSize({ resetPage: true });
            return;
          }
          this.fileManager.pageSize = size === 'all' ? 99999 : size;
          this.fileManager.currentPage = 1;
          this.loadFileListWithoutLoading(this.fileManager.currentFolder);
        },
        // 加载文件列表，不显示加载动画。
        loadFileListWithoutLoading(folderId) {
          this.fileManager.currentFolder = folderId || 'root';
          if (this.isFileManagerPageSizeAuto()) {
            this.fileManager.pageSize = this.calculateAutoPageSize('filemanager');
          }
          return this.loadCurrentFileManagerList();
        },

        // 账号切换时，如果之前的目录已不可用，则回到网盘根目录。
        loadFileListWithFallback(folderId) {
          this.fileManager.currentFolder = folderId || 'root';
          return this.loadCurrentFileManagerList({ fallback: true });
        },

        async loadCurrentFileManagerList({ fallback = false } = {}) {
          const params = this.buildFileManagerApiParams();
          const requestId = ++this.fileManager.listRequestId;
          const isCurrent = () => requestId === this.fileManager.listRequestId && this.isCurrentFileManagerList(params);
          try {
            const { data } = await axios.get('/file_list', { params });
            if (!isCurrent()) return;
            if (!data.success) throw new Error(data.message);
            this.applyFileManagerList(data.data, params);
            this.detectFileManagerNamingMode();
            this.refineAutoPageSizeAfterRender('filemanager');
          } catch (error) {
            if (!isCurrent()) return;
            console.error('获取文件列表失败:', error);
            if (fallback && params.folder_id !== 'root') {
              this.fallbackToRoot();
            } else {
              this.fileManager.hasLoaded = true;
            }
          }
        },

        // fallback到根目录的方法
        fallbackToRoot() {
          this.fileManager.currentFolder = 'root';
          this.fileManager.paths = [];
          this.fileManager.currentPage = 1;

          // 更新localStorage中的当前目录（为每个账号单独保存）
          localStorage.setItem(`quarkAutoSave_fileManagerLastFolder_${this.fileManager.selectedAccountIndex}`, 'root');

          // 重新加载根目录
          this.loadFileListWithoutLoading('root');
        },
        // cancelBatchRename和applyBatchRename方法已删除，功能已整合到fileSelectModal中
        handleFileManagerOutsideClick(event) {
          // 如果当前不是文件整理页面或者没有选中的文件，则不处理
          if (this.activeTab !== 'filemanager' || this.fileManager.selectedFiles.length === 0) {
            return;
          }

          // 如果有文件正在编辑状态，不处理文件选择逻辑，让重命名处理器优先处理
          const editingFile = this.fileManager.fileList.find(file => file._editing);
          if (editingFile) {
            return;
          }

          // 在表格及分类整理面板内保留选中状态。
          if (!event.target.closest('.table.selectable-files, .library-transfer-organize, .library-batch-organize')) {
            this.clearFileManagerSelection();
          }
        },
        deleteSelectedFilesForManager(clickedFid, clickedFname, isDir, deleteRecords = false) {
          // 无选中时，删除当前点击的单个项目
          if (this.fileManager.selectedFiles.length === 0) {
            this.deleteFile({ fid: clickedFid, file_name: clickedFname, dir: isDir });
            return;
          }
          
          // 点击项不在选中列表中，只删除当前点击的单个项目
          if (!this.fileManager.selectedFiles.includes(clickedFid)) {
            this.deleteFile({ fid: clickedFid, file_name: clickedFname, dir: isDir });
            return;
          }
          
          // 多选删除（含全选：文件与文件夹混合）
          const selectedCount = this.fileManager.selectedFiles.length;
          
          // 根据选中数量使用不同的确认提示
          let confirmMessage = selectedCount === 1 
            ? `确定要删除此项目吗？` 
            : `确定要删除选中的 ${selectedCount} 个项目吗？`;
            
          if (confirm(confirmMessage)) {
            // 获取当前路径作为save_path参数
            let save_path = "";
            if (this.fileManager && this.fileManager.paths) {
              save_path = this.fileManager.paths.map(item => item.name).join("/");
            }
            
            // 创建一个Promise数组来处理所有删除请求
            const deletePromises = this.fileManager.selectedFiles.map(fid => {
              const fileInfo = this.getFileManagerItemInfo(fid);
              
              return axios.post('/delete_file', {
                fid: fid,
                file_name: fileInfo.file_name,
                delete_records: deleteRecords,
                save_path: save_path,
                account_index: this.fileManager.selectedAccountIndex
              })
                .then(response => {
                  return { fid: fid, success: response.data.code === 0, deleted_records: response.data.deleted_records || 0 };
                })
                .catch(error => {
                  return { fid: fid, success: false, deleted_records: 0 };
                });
            });
            
            // 等待所有删除请求完成
            Promise.all(deletePromises)
              .then(results => {
                // 统计成功和失败的数量
                const successCount = results.filter(r => r.success).length;
                const failCount = results.length - successCount;
                
                // 显示结果
                if (failCount > 0) {
                  alert(`成功删除 ${successCount} 个项目，${failCount} 个项目删除失败`);
                } else {
                  this.showToast(`成功删除 ${successCount} 个项目`);
                }

                // 如果有成功删除的文件，刷新文件列表以确保缓存同步
                if (successCount > 0) {
                  this.clearFileManagerSelection();
                  this.refreshCurrentFolderCache();
                  // 如果命名预览模态框是打开的，也要刷新它
                  if ($('#fileSelectModal').hasClass('show')) {
                    this.showFileManagerNamingPreview(this.fileSelect.previewFolderId || this.fileManager.currentFolder);
                  }
                }
              });
          }
        },
        detectFileManagerNamingMode() {
          // 检测是否为顺序命名模式或剧集命名模式
          const currentValue = this.fileManager.pattern;
          
          if (currentValue !== undefined) {
            // 检查是否包含完整的{}占位符（确保不是分开的{和}）
            const isSequenceNaming = currentValue.includes('{}');
            
            // 如果不是顺序命名模式，检查是否包含完整的[]占位符
            const isEpisodeNaming = !isSequenceNaming && currentValue.includes('[]');
            
            // 处理模式切换
            if (isSequenceNaming) {
              // 切换到顺序命名模式
              this.fileManager.use_sequence_naming = true;
              this.fileManager.use_episode_naming = false;
            } else if (isEpisodeNaming) {
              // 切换到剧集命名模式
              this.fileManager.use_sequence_naming = false;
              this.fileManager.use_episode_naming = true;
            } else {
              // 切换到正则命名模式
              this.fileManager.use_sequence_naming = false;
              this.fileManager.use_episode_naming = false;
            }
          }
        },
        cancelPreviewRename() {
          $('#fileSelectModal').modal('hide');
        },
        async applyPreviewRename() {
          if (this.modalLoading) return;
          this.modalLoading = true;
          try {
            const renameList = this.fileSelect.fileList.filter(f => f.file_name_re && f.file_name_re !== '×' && !f.file_name_re.startsWith('×'));
            if (renameList.length === 0) {
              this.showToast('没有可重命名的项目');
              this.modalLoading = false;
              return;
            }
            // 只传 file_id 和 new_name，并加上 save_path
            const files = renameList.map(f => ({
              file_id: f.fid,
              new_name: f.file_name_re,
              old_name: f.file_name // 传递原文件名，便于撤销
            }));
            const save_path = this.fileSelect.previewFolderId || this.fileManager.currentFolder;
            const response = await axios.post('/batch_rename', {
              files,
              save_path,
              // 添加账号索引参数，使用文件整理页面选中的账号
              account_index: this.fileManager.selectedAccountIndex
            });
            if (response.data.success) {
              this.showToast(`成功重命名 ${response.data.success_count || files.length} 个项目`);
              // 强制刷新文件列表缓存
              this.refreshCurrentFolderCache();
              $('#fileSelectModal').modal('hide');
              this.fileSelect.canUndoRename = true; // 重命名后立即可撤销
            } else {
              this.showToast(response.data.message || '重命名失败');
            }
          } catch (e) {
            this.showToast('重命名请求失败');
          }
          this.modalLoading = false;
        },
        async undoPreviewRename() {
          if (this.modalLoading) return;
          this.modalLoading = true;
          try {
            const save_path = this.fileSelect.previewFolderId || this.fileManager.currentFolder;
            const response = await axios.post('/undo_rename', {
              save_path,
              // 添加账号索引参数，使用文件整理页面选中的账号
              account_index: this.fileManager.selectedAccountIndex
            });
            if (response.data.success) {
              this.showToast(`成功撤销 ${response.data.success_count} 个项目重命名`);
              this.showFileManagerNamingPreview(save_path);
              // 强制刷新文件列表缓存
              this.refreshCurrentFolderCache();
              // 撤销后如无可撤销项再设为false（由showFileManagerNamingPreview刷新）
            } else {
              this.showToast(response.data.message || '撤销失败');
              this.fileSelect.canUndoRename = false;
            }
          } catch (e) {
            this.showToast('撤销失败: ' + (e.message || e));
            this.fileSelect.canUndoRename = false;
          }
          this.modalLoading = false;
        },
        // 影视发现相关方法
        selectMainCategory(categoryKey) {
          this.discovery.searchRequestId += 1;
          this.discovery.isSearching = false;
          this.discovery.isSearchMode = false;
          this.discovery.selectedMainCategory = categoryKey;
          // 保存主榜单选择到localStorage
          localStorage.setItem('discovery_main_category', categoryKey);

          // 重置子分类为第一个选项
          const subCategories = this.discovery.subCategories[categoryKey];
          if (subCategories && subCategories.length > 0) {
            this.discovery.selectedSubCategory = subCategories[0].key;
            // 保存子榜单选择到localStorage
            localStorage.setItem('discovery_sub_category', subCategories[0].key);
          }
          // 加载新的榜单数据
          this.loadDiscoveryData();
        },
        selectSubCategory(subCategoryKey) {
          this.discovery.searchRequestId += 1;
          this.discovery.isSearching = false;
          this.discovery.isSearchMode = false;
          this.discovery.selectedSubCategory = subCategoryKey;
          // 保存子榜单选择到localStorage
          localStorage.setItem('discovery_sub_category', subCategoryKey);
          // 加载新的榜单数据
          this.loadDiscoveryData();
        },
        initializeDiscoverySelection() {
          // 验证从localStorage读取的主榜单是否有效
          const savedMainCategory = localStorage.getItem('discovery_main_category');
          const validMainCategories = this.discovery.mainCategories.map(cat => cat.key);

          if (savedMainCategory && validMainCategories.includes(savedMainCategory)) {
            this.discovery.selectedMainCategory = savedMainCategory;
          } else {
            // 如果无效，使用默认值并更新localStorage
            this.discovery.selectedMainCategory = 'movie_hot';
            localStorage.setItem('discovery_main_category', 'movie_hot');
          }

          // 验证从localStorage读取的子榜单是否有效
          const savedSubCategory = localStorage.getItem('discovery_sub_category');
          const validSubCategories = this.discovery.subCategories[this.discovery.selectedMainCategory];

          if (savedSubCategory && validSubCategories && validSubCategories.some(sub => sub.key === savedSubCategory)) {
            this.discovery.selectedSubCategory = savedSubCategory;
          } else {
            // 如果无效，使用该主榜单的第一个子榜单
            if (validSubCategories && validSubCategories.length > 0) {
              this.discovery.selectedSubCategory = validSubCategories[0].key;
              localStorage.setItem('discovery_sub_category', validSubCategories[0].key);
            }
          }
        },
        setDiscoverySearchType(type) {
          if (!['all', 'movie', 'tv'].includes(type)) return;
          this.discovery.searchType = type;
          if (this.discovery.isSearchOpen && this.discovery.isSearchMode && this.discovery.searchQuery.trim()) {
            this.searchDiscovery();
          }
        },
        openDiscoverySearch() {
          this.discovery.searchRequestId += 1;
          this.discovery.discoveryRequestId += 1;
          this.discovery.isSearching = false;
          this.discovery.isSearchMode = false;
          this.discovery.isSearchOpen = true;
          this.discovery.error = null;
          this.$nextTick(() => {
            const input = this.$refs.discoverySearchInput;
            if (input && typeof input.focus === 'function') {
              input.focus();
            }
          });
        },
        clearDiscoverySearch() {
          this.discovery.searchRequestId += 1;
          this.discovery.discoveryRequestId += 1;
          this.discovery.isSearching = false;
          this.discovery.searchQuery = '';
          this.discovery.items = [];
          this.discovery.isSearchMode = false;
          this.discovery.isSearchOpen = false;
          this.discovery.error = null;
          this.loadDiscoveryData();
        },
        async searchDiscovery() {
          const query = this.discovery.searchQuery.trim();
          if (!query) {
            this.discovery.searchRequestId += 1;
            this.discovery.isSearching = false;
            this.discovery.isSearchMode = false;
            this.discovery.items = [];
            this.discovery.error = null;
            return;
          }

          this.discovery.isInitialized = true;
          this.discovery.isSearchMode = true;
          this.discovery.items = [];

          if (!this.formData.tmdb_api_key) {
            this.discovery.error = '请先在系统配置中填写 TMDB API 密钥';
            this.discovery.hasLoaded = true;
            return;
          }

          this.discovery.isSearching = true;
          this.discovery.error = null;
          const requestId = ++this.discovery.searchRequestId;
          try {
            const configuredLimit = Number(this.formData.file_performance && this.formData.file_performance.discovery_items_count) || 20;
            const response = await axios.get('/api/tmdb/search', {
              params: {
                query: query,
                type: this.discovery.searchType,
                limit: Math.max(1, Math.min(configuredLimit, 50))
              }
            });

            if (response.data.success) {
              if (requestId !== this.discovery.searchRequestId) return;
              this.discovery.items = response.data.data.items || [];
              this.discovery.isSearchMode = true;
              this.checkMediaStatus(requestId, 'search');
            } else {
              if (requestId !== this.discovery.searchRequestId) return;
              this.discovery.error = response.data.message || '搜索影视失败';
            }
          } catch (error) {
            console.error('TMDB 搜索失败:', error);
            if (requestId !== this.discovery.searchRequestId) return;
            this.discovery.error = (error.response && error.response.data && error.response.data.message) || '网络错误，请稍后重试';
          } finally {
            if (requestId === this.discovery.searchRequestId) {
              this.discovery.isSearching = false;
              this.discovery.hasLoaded = true;
            }
          }
        },
        async loadDiscoveryData() {
          if (this.discovery.isSearchOpen) {
            if (this.discovery.isSearchMode && this.discovery.searchQuery.trim()) {
              return this.searchDiscovery();
            }
            return;
          }
          // 如果配置还没有加载完成，直接返回，不清空现有数据
          if (!this.formData.file_performance || this.formData.file_performance.discovery_items_count === undefined) {
            return;
          }

          // 标记为已初始化
          this.discovery.isInitialized = true;

          // 只有在首次加载时才显示加载状态，避免页面刷新时的闪烁
          if (!this.discovery.hasLoaded) {
            this.discovery.hasLoaded = false;
            this.discovery.items = [];
          }
          this.discovery.error = null;
          const requestId = ++this.discovery.discoveryRequestId;

          try {
            // 构建API路径 - 使用通用接口
            let apiPath = '';
            // 使用配置的影视榜单项目数量，如果没有配置则使用默认值30
            const itemsCount = this.formData.file_performance.discovery_items_count || 30;
            let params = { limit: itemsCount };
            const mainCategory = this.discovery.selectedMainCategory;
            const subCategory = this.discovery.selectedSubCategory;

            if (mainCategory.startsWith('movie_')) {
              apiPath = '/api/douban/movie/recent_hot';
              // 映射分类参数
              const categoryMapping = {
                'movie_hot': '热门',
                'movie_latest': '最新',
                'movie_top': '豆瓣高分',
                'movie_underrated': '冷门佳片'
              };
              params.category = categoryMapping[mainCategory] || '热门';
              params.type = subCategory;
            } else if (mainCategory.startsWith('tv_')) {
              apiPath = '/api/douban/tv/recent_hot';
              // 映射分类参数
              if (mainCategory === 'tv_drama') {
                params.category = 'tv';
                params.type = subCategory;
              } else if (mainCategory === 'tv_animation') {
                params.category = 'tv';
                params.type = subCategory; // 使用子榜的key值'动画'
              } else if (mainCategory === 'tv_variety') {
                params.category = 'show';
                params.type = subCategory;
              } else if (mainCategory === 'tv_documentary') {
                params.category = 'tv';
                params.type = subCategory; // 使用子榜的key值'纪录片'
              } else {
                params.category = 'tv';
                params.type = subCategory;
              }
            }

            const response = await axios.get(apiPath, {
              params: params
            });

            if (response.data.success) {
              if (requestId !== this.discovery.discoveryRequestId || this.discovery.isSearchOpen) return;
              this.discovery.items = response.data.data.items || [];
              this.checkMediaStatus(requestId, 'discovery');
            } else {
              if (requestId !== this.discovery.discoveryRequestId || this.discovery.isSearchOpen) return;
              this.discovery.error = response.data.message || '获取榜单数据失败';
            }
          } catch (error) {
            console.error('获取豆瓣榜单失败:', error);
            if (requestId !== this.discovery.discoveryRequestId || this.discovery.isSearchOpen) return;
            this.discovery.error = '网络错误，请稍后重试';
          } finally {
            if (requestId === this.discovery.discoveryRequestId && !this.discovery.isSearchOpen) {
              this.discovery.hasLoaded = true;
            }
          }
        },
        async checkMediaStatus(requestId, source) {
          // 防止快速切换时旧请求结果覆盖新数据
          const trackId = source === 'search' ? 'searchRequestId' : 'discoveryRequestId';
          const currentId = this.discovery[trackId];
          if (requestId !== currentId) return;
          try {
            // 先补豆瓣 IMDb ID（后端带缓存，命中缓存时几乎零开销），
            // 这样即便豆瓣与 TMDB 译名不同，也能凭 IMDb 判断是否已入库
            await this.ensureDiscoveryImdbIds(requestId, trackId);
            if (this.discovery[trackId] !== requestId) return;
            const payload = (this.discovery.items || []).map(item => ({
              id: item.id,
              title: item.title,
              year: item.year,
              tmdb_id: item.tmdb_id,
              imdb_id: item.imdb_id,
              media_type: item.media_type,
              content_type: item.content_type || this.getDiscoveryContentType(item)
            }));
            // 空列表也要请求：用于取回各媒体服务器的 configured 状态，决定角标是否显示
            const res = await axios.post('/api/media/check_items', { items: payload });
            if (res.data && res.data.success) {
              if (this.discovery[trackId] !== requestId) return;
              const data = res.data.data || {};
              this.mediaStatusMap = data.status_map || {};
              this.mediaStatusConfigured = data.configured || { emby: false, feiniu: false };
              this.mediaStatusErrors = data.errors || {};
              this.mediaStatusLoaded = true;
            }
          } catch (e) {
            console.error('媒体库入库状态检查失败:', e);
          }
        },
        // 为豆瓣榜单卡批量补齐 IMDb ID，并把结果写回卡片（后续比对/重绘直接复用）
        async ensureDiscoveryImdbIds(requestId, trackId) {
          const pending = (this.discovery.items || []).filter(item =>
            !item.tmdb_id && !item.imdb_id && item.id && /^\d+$/.test(String(item.id))
          );
          if (!pending.length) return;
          const subjectIds = pending.map(item => String(item.id));
          try {
            const res = await axios.post('/api/douban/imdb_map', {
              items: pending.map(item => ({
                id: String(item.id),
                title: item.title,
                year: item.year,
                is_tv: (item.content_type || this.getDiscoveryContentType(item)) !== 'movie'
              }))
            });
            if (this.discovery[trackId] !== requestId) return;
            const imdbMap = (res.data && res.data.success && res.data.data && res.data.data.imdb_map) || {};
            this.discovery.items.forEach(item => {
              const info = imdbMap[String(item.id)];
              if (info && info.imdb_id) {
                item.imdb_id = info.imdb_id;
              }
            });
            // 记录本轮豆瓣侧仍拿不到 IMDb 的条目，tooltip 里如实说明
            this.discoveryImdbMissing = subjectIds.filter(id => {
              const info = imdbMap[id];
              return !info || !info.imdb_id;
            });
          } catch (e) {
            console.warn('补全豆瓣 IMDb ID 失败:', e);
          }
        },
        getMediaStatusKey(item) {
          if (item.tmdb_id && item.media_type) {
            return `tmdb-${item.media_type}-${item.tmdb_id}`;
          }
          if (item.tmdb_id) {
            return `tmdb-${item.tmdb_id}`;
          }
          return `title-${item.title}-${item.year || ''}`;
        },
        getMediaStatus(item) {
          const key = this.getMediaStatusKey(item);
          return this.mediaStatusMap[key] || null;
        },
        getMediaStatusClass(item) {
          const status = this.getMediaStatus(item);
          if (status && status.in_library) return 'in-library';
          return 'not-in-library';
        },
        getMediaStatusIcon(item) {
          const status = this.getMediaStatus(item);
          if (status && status.in_library) return 'bi bi-check-circle-fill';
          return 'bi bi-x-circle-fill';
        },
        getMediaStatusTooltip(item) {
          const status = this.getMediaStatus(item);
          const details = (status && Array.isArray(status.details)) ? status.details : [];
          if (!details.length) return '未在媒体库入库';
          const lines = details.map(detail => {
            const label = detail.label || (detail.source === 'feiniu' ? '飞牛影视' : 'Emby');
            if (detail.in_library) {
              // imdb：整剧 IMDb 命中；imdb-season：豆瓣填的是「这一季」的 IMDb，按季对上
              let via = '';
              const matchBy = detail.match_by || '';
              if (matchBy === 'imdb') via = '（IMDb 匹配）';
              else if (matchBy === 'imdb-season') via = '（季 IMDb 匹配）';
              else if (matchBy === 'tmdb') via = '（TMDB 匹配）';
              const seasonList = String(detail.seasons || '')
                .split(',').filter(Boolean).map(s => '第' + s + '季').join('、');
              return seasonList ? `已在 ${label} 入库: ${seasonList}${via}` : `已在 ${label} 入库${via}`;
            }
            if (detail.cache_empty) {
              return `${label}：媒体库缓存为空，请先在插件设置中拉取`;
            }
            let line = `未在 ${label} 入库`;
            if (detail.source === 'emby' && !item.tmdb_id && !item.imdb_id
                && this.discoveryImdbMissing.includes(String(item.id))) {
              line += '（豆瓣无 IMDb，按名称比对）';
            }
            return line;
          });
          return lines.join('\n');
        },
        async refreshMediaCache(source = 'emby') {
          if (!Object.prototype.hasOwnProperty.call(this.mediaRefreshing, source)) return;
          if (this.mediaRefreshing[source]) return;
          this.mediaRefreshing[source] = true;
          try {
            const res = await axios.post('/api/media/refresh_cache', { source });
            if (res.data && res.data.success) {
              this.showToast(res.data.message || (source === 'emby' ? 'Emby 媒体库缓存已更新' : '飞牛影视媒体库缓存已更新'));
              // 刷新成功后重新检查当前发现页的入库状态
              const requestId = this.discovery.isSearchMode
                ? this.discovery.searchRequestId
                : this.discovery.discoveryRequestId;
              await this.checkMediaStatus(requestId, this.discovery.isSearchMode ? 'search' : 'discovery');
            } else {
              this.showToast((res.data && res.data.message) || '刷新失败');
            }
          } catch (e) {
            console.error(`刷新 ${source === 'emby' ? 'Emby' : '飞牛影视'} 缓存失败:`, e);
            const serverMessage = e && e.response && e.response.data && e.response.data.message;
            this.showToast(serverMessage || '刷新失败');
          } finally {
            this.mediaRefreshing[source] = false;
          }
        },
        openDoubanPage(item) {
          if (item.url) {
            window.open(item.url, '_blank');
          } else if (item.id) {
            // 构建豆瓣页面URL
            const doubanUrl = `https://movie.douban.com/subject/${item.id}/`;
            window.open(doubanUrl, '_blank');
          }
        },

        getMovieDetails(item) {
          // 处理card_subtitle信息用于海报悬停显示
          // 格式: 年份 / 地区 / 类型 / 导演 / 主演
          if (item.card_subtitle) {
            const parts = item.card_subtitle.split(' / ');
            const details = [];

            if (parts.length >= 1 && parts[0]) {
              details.push({ text: parts[0], type: 'year' }); // 年份
            }
            if (parts.length >= 2 && parts[1]) {
              details.push({ text: parts[1], type: 'region' }); // 地区
            }
            if (parts.length >= 3 && parts[2]) {
              details.push({ text: parts[2], type: 'genre' }); // 类型
            }
            if (parts.length >= 4 && parts[3]) {
              // 处理导演信息，不限制数量，通过CSS限制显示行数
              const directors = parts[3].trim();
              if (directors) {
                details.push({ text: directors, type: 'director' });
              }
            }
            if (parts.length >= 5 && parts[4]) {
              details.push({ text: parts[4], type: 'cast' }); // 主演
            }

            return details;
          }
          return [];
        },
        createGradientFromImage(imgElement) {
          // 从图片提取颜色生成渐变背景
          try {
            const canvas = document.createElement('canvas');
            const ctx = canvas.getContext('2d');

            // 设置canvas尺寸
            canvas.width = imgElement.naturalWidth || imgElement.width || 200;
            canvas.height = imgElement.naturalHeight || imgElement.height || 300;

            // 绘制图片到canvas
            ctx.drawImage(imgElement, 0, 0, canvas.width, canvas.height);

            // 固定四个非对称点位
            const fixedPoints = [
              { x: Math.floor(canvas.width * 0.2), y: Math.floor(canvas.height * 0.15), pos: '20% 15%' },
              { x: Math.floor(canvas.width * 0.8), y: Math.floor(canvas.height * 0.35), pos: '80% 35%' },
              { x: Math.floor(canvas.width * 0.15), y: Math.floor(canvas.height * 0.7), pos: '15% 70%' },
              { x: Math.floor(canvas.width * 0.65), y: Math.floor(canvas.height * 0.85), pos: '65% 85%' }
            ];

            const colors = [];

            // 从四个固定点位提取颜色
            fixedPoints.forEach(point => {
              const pixel = ctx.getImageData(point.x, point.y, 1, 1).data;
              // 降低亮度以便更好显示文本
              const darkenFactor = 0.6; // 降低到60%亮度
              const r = Math.floor(pixel[0] * darkenFactor);
              const g = Math.floor(pixel[1] * darkenFactor);
              const b = Math.floor(pixel[2] * darkenFactor);
              const alpha = 0.9;
              colors.push(`rgba(${r}, ${g}, ${b}, ${alpha})`);
            });

            // 使用多个径向渐变叠加，模拟全方位渐变效果
            const gradients = [
              `radial-gradient(circle at 20% 15%, ${colors[0]} 0%, transparent 80%)`,
              `radial-gradient(circle at 80% 35%, ${colors[1]} 0%, transparent 80%)`,
              `radial-gradient(circle at 15% 70%, ${colors[2]} 0%, transparent 80%)`,
              `radial-gradient(circle at 65% 85%, ${colors[3]} 0%, transparent 80%)`,
              `radial-gradient(ellipse at center, rgba(0,0,0,0.3) 0%, rgba(0,0,0,0.7) 100%)`
            ];

            return gradients.join(', ');

          } catch (error) {
            console.warn('无法从图片提取颜色:', error);
            // 降级为统一的深色背景（使用主题变量 --dark-text-color）
            return 'var(--dark-text-color)';
          }
        },
        handlePosterHover(event, item) {
          // 处理海报悬停事件
          const posterElement = event.currentTarget;
          const imgElement = posterElement.querySelector('img');
          const overlayElement = posterElement.querySelector('.discovery-poster-overlay');

          if (imgElement && overlayElement) {
            if (imgElement.complete) {
              const gradient = this.createGradientFromImage(imgElement);
              overlayElement.style.background = gradient;
            } else {
              // 图片未完成加载时，直接使用降级颜色
              overlayElement.style.background = 'rgba(10, 8, 30, 0.88)';
            }
          }
        },

        // 内容管理页面的海报悬停处理
        handleManagementPosterHover(event, task) {
          const posterElement = event.currentTarget;
          const overlayElement = posterElement.querySelector('.discovery-poster-overlay');

          if (overlayElement) {
            // 检查任务是否匹配
            const isMatched = task.matched_show_name && task.matched_show_name.trim() !== '';
            
            if (isMatched) {
              // 匹配的任务：从图片提取颜色
              const imgElement = posterElement.querySelector('img');
              if (imgElement && imgElement.complete) {
                const gradient = this.createGradientFromImage(imgElement);
                overlayElement.style.background = gradient;
              } else {
                overlayElement.style.background = 'rgba(10, 8, 30, 0.88)';
              }
            } else {
              // 未匹配的任务：使用固定颜色
              overlayElement.style.background = 'rgba(10, 8, 30, 0.88)';
            }
          }
        },
        handleImageError(event) {
          // 图片加载失败时显示默认图片
          console.warn('海报加载失败:', event.target.src);
          event.target.src = '/static/images/no-poster.svg';
        },
        // 处理任务列表海报图片加载成功
        // 注意：必须用 $set 而非直接赋值 obj[key]=true。
        // tasklistPosterLoaded 初始为空对象，Vue 2 无法检测对象新增属性，
        // 直接赋值不会触发重新渲染，导致依赖它的按钮行（含编辑元数据按钮）永远不显示。
        handleTasklistPosterLoaded(taskName) {
          if (taskName) {
            this.tasklistPosterLoaded[taskName] = true;
          }
        },
        // 处理任务列表海报图片加载错误
        handleTasklistImageError(event, taskName) {
          // 图片加载失败时显示默认图片
          const img = event.target;
          const originalSrc = img.src;
          
          // 如果已经是默认图片，避免无限循环
          if (originalSrc.includes('no-poster.svg')) {
            return;
          }
          
          // 设置为默认图片
          img.src = '/static/images/no-poster.svg';
          
          // 标记为已加载，确保UI能正常显示（即使图片加载失败）
          if (taskName) {
            this.tasklistPosterLoaded[taskName] = true;
          }
          
          // 仅在调试模式下输出警告
          if (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') {
            console.debug('任务列表海报加载失败:', taskName, originalSrc);
          }
        },
        getProxiedImageUrl(originalUrl) {
          // 检查是否为豆瓣图片URL，如果是则使用后端代理绕过防盗链限制
          if (!originalUrl) return '/static/images/no-poster.svg';
          
          // 检查是否为豆瓣图片地址
          const doubanDomains = ['douban.com', 'doubanio.com'];
          const isDoubanImage = doubanDomains.some(domain => originalUrl.includes(domain));
          
          if (isDoubanImage) {
            // 使用后端代理接口，通过URL编码传递图片地址
            const encodedUrl = encodeURIComponent(originalUrl);
            return `/api/proxy/douban-image?url=${encodedUrl}`;
          }
          
          // 非豆瓣图片直接返回原URL
          return originalUrl;
        },
        createTaskFromDiscovery(item) {
          // 从影视发现页面创建任务
          try {
            // 强制切换为创建模式并重置表单
            this.createTask.isEditMode = false;
            this.createTask.editTaskIndex = null;
            this.createTask.error = null;
            this.resetCreateTaskShareAuthorState();
            // 使用 newTask 的完整结构初始化，再由智能填充覆盖
            this.createTask.taskData = { ...this.newTask };
            // 应用系统配置的执行周期默认选项
            this.createTask.taskData.execution_mode = this.formData.execution_mode || 'manual';

            // 存储影视作品数据，并提取年份信息
            const movieData = { ...item };
            // 如果没有year字段，尝试从card_subtitle中提取
            if (!movieData.year && movieData.card_subtitle) {
              const yearFromSubtitle = this.extractYearFromCardSubtitle(movieData.card_subtitle);
              if (yearFromSubtitle) {
                movieData.year = yearFromSubtitle;
              }
            }
            this.createTask.movieData = movieData;

            // 智能填充任务数据
            this.smartFillTaskData(item, movieData);
            this.applyTmdbMatchFromDiscovery(item, movieData);

            // 打开创建任务模态框
            $('#createTaskModal').modal('show');

            // 如果启用了自动搜索资源且配置了有效的搜索来源，自动触发资源搜索
            this.$nextTick(() => {
              if (this.formData.task_settings.auto_search_resources === 'enabled' &&
                  this.hasAnyValidSearchSource() &&
                  this.createTask.taskData.taskname) {
                this.searchSuggestions(-1, this.createTask.taskData.taskname);
              }
            });
          } catch (error) {
            console.error('创建任务时出错:', error);
          }
        },
        openCreateTaskModal() {
          // 从任务列表页面创建任务（不传递影视数据）
          try {
            // 清空影视数据
            this.createTask.movieData = null;
            // 重置编辑模式状态
            this.createTask.isEditMode = false;
            this.createTask.editTaskIndex = null;
            this.resetCreateTaskShareAuthorState();
            
            // 重置任务数据为默认值，使用 newTask 的完整结构
            this.createTask.taskData = { ...this.newTask };
            // 应用系统配置的执行周期默认选项
            this.createTask.taskData.execution_mode = this.formData.execution_mode || 'manual';
            
            // 如果有上一个任务，继承保存路径和命名规则
            let lastTask = null;
            if (this.formData.tasklist && this.formData.tasklist.length > 0) {
              // 使用新的筛选逻辑：根据当前视图筛选条件获取对应类型中编号最大的任务
              lastTask = this.getLastTaskByCurrentFilter();
              if (lastTask) {
                this.createTask.taskData.savepath = lastTask.savepath || "";
                this.createTask.taskData.pattern = lastTask.pattern || "";
                this.createTask.taskData.replace = lastTask.replace || "";
                
                // 继承命名规则选择模式
                this.createTask.taskData.use_sequence_naming = lastTask.use_sequence_naming || false;
                this.createTask.taskData.use_episode_naming = lastTask.use_episode_naming || false;
                this.createTask.taskData.sequence_naming = lastTask.sequence_naming || "";
                this.createTask.taskData.episode_naming = lastTask.episode_naming || "";
              }
            }

            // 根据当前视图筛选条件设置新任务的内容类型（与 addTask 保持一致）
            if (this.tasklist && this.tasklist.selectedType && this.tasklist.selectedType !== 'all') {
              if (!this.createTask.taskData.calendar_info) {
                this.createTask.taskData.calendar_info = {};
              }
              if (!this.createTask.taskData.calendar_info.extracted) {
                this.createTask.taskData.calendar_info.extracted = {};
              }
              this.createTask.taskData.calendar_info.extracted.content_type = this.tasklist.selectedType;
              this.createTask.taskData.content_type = this.tasklist.selectedType;
            } else if (lastTask) {
              // 如果当前未按类型筛选，则继承最后一个任务的内容类型（如果有）
              const inheritedType =
                ((lastTask.calendar_info || {}).extracted || {}).content_type ||
                lastTask.content_type ||
                '';
              if (inheritedType) {
                if (!this.createTask.taskData.calendar_info) {
                  this.createTask.taskData.calendar_info = {};
                }
                if (!this.createTask.taskData.calendar_info.extracted) {
                  this.createTask.taskData.calendar_info.extracted = {};
                }
                this.createTask.taskData.calendar_info.extracted.content_type = inheritedType;
                this.createTask.taskData.content_type = inheritedType;
              }
            }
            
            // 应用全局插件配置
            this.applyGlobalPluginConfig(this.createTask.taskData);
            
            // 打开创建任务模态框
            $('#createTaskModal').modal('show');
          } catch (error) {
            console.error('打开创建任务模态框时出错:', error);
          }
        },
        // 打开编辑任务模态框
        // 更新任务列表的元数据（用于热更新TMDB匹配信息）
        // 优化：增加超时时间和错误处理
        async updateTasklistMetadata(delay = 0) {
          const updateMetadata = async () => {
            try {
              // 获取最新的任务元数据，包括TMDB匹配信息
              const tasksResponse = await axios.get('/api/calendar/tasks', {
                timeout: 30000 // 增加到30秒超时
              });
              if (tasksResponse.data && tasksResponse.data.success) {
                this.setCalendarTasks(tasksResponse.data.data.tasks);
                this.calendar.taskNames = this.calendar.tasks.map(task => task.task_name);
                
                // 更新任务列表的内容类型，确保类型筛选按钮能热更新
                try {
                  const rawTypes = tasksResponse.data.data.content_types || [];
                  this.updateContentTypes(rawTypes);
                } catch (e) {
                  console.warn('更新内容类型失败:', e);
                }
                
                console.log('任务列表元数据已更新，包含TMDB匹配信息');
              }
            } catch (error) {
              // 静默处理错误，避免影响用户体验
              console.debug('更新任务列表元数据失败（不影响功能）:', error.message);
            }
          };
          
          if (delay > 0) {
            // 延迟更新，给TMDB匹配一些时间
            setTimeout(updateMetadata, delay);
          } else {
            updateMetadata();
          }
        },
        hasAnyValidSearchSource() {
          const src = this.formData.source || {};
          const cs = src.cloudsaver || {};
          const ps = src.pansou || {};
          const csValid = cs.server && cs.username && cs.password;
          const psValid = ps.server;
          return !!(csValid || psValid);
        },
        getDiscoveryContentType(item) {
          const itemType = item && item.content_type;
          if (['movie', 'tv', 'anime', 'variety', 'documentary'].includes(itemType)) {
            return itemType;
          }

          const categoryTypeMap = {
            movie_hot: 'movie',
            movie_latest: 'movie',
            movie_top: 'movie',
            movie_underrated: 'movie',
            tv_drama: 'tv',
            tv_animation: 'anime',
            tv_variety: 'variety',
            tv_documentary: 'documentary'
          };
          return categoryTypeMap[this.discovery.selectedMainCategory] || 'movie';
        },
        applyTmdbMatchFromDiscovery(item, movieData) {
          const mediaType = item && item.media_type;
          const tmdbId = Number(item && item.tmdb_id);
          const hasTmdbMeta = Number.isInteger(tmdbId) && tmdbId > 0 && ['movie', 'tv'].includes(mediaType);

          const calendarInfo = this.createTask.taskData.calendar_info || {};
          const extracted = calendarInfo.extracted || {};
          const showName = this.createTask.taskData.taskname || movieData.title || '';

          // 榜单卡片（无 tmdb_id/media_type）也能拿到正确的剧名：
          // 把 show_name 写进 extracted，让后端无需从保存路径猜剧名（否则季目录
          // 如 "Season 03" 会被当成剧名去 TMDB 搜索，可能匹配到无关节目）。
          calendarInfo.extracted = {
            ...extracted,
            show_name: showName,
            year: movieData.year || '',
            content_type: this.createTask.taskData.content_type || this.getDiscoveryContentType(item)
          };

          // 只有带 TMDB 元数据（如搜索卡片）时，才写入用户已选的 ID；
          // 后台会补齐名称、季和本地海报。
          if (hasTmdbMeta) {
            calendarInfo.match = {
              ...(calendarInfo.match || {}),
              tmdb_id: tmdbId,
              media_type: mediaType
            };
          }
          this.createTask.taskData['calendar_info'] = calendarInfo;
        },
        smartFillTaskData(item, movieData) {
          // 智能填充任务数据
          const taskSettings = this.formData.task_settings || {};
          // 搜索结果自带媒体类型，榜单项则继续使用当前分类的既有规则。
          const contentType = this.getDiscoveryContentType(item);
          const isTvContent = contentType !== 'movie';

          // 设置内容类型到任务数据
          this.createTask.taskData.content_type = contentType;
          // 确保 calendar_info 结构存在
          if (!this.createTask.taskData.calendar_info) {
            this.createTask.taskData.calendar_info = {};
          }
          if (!this.createTask.taskData.calendar_info.extracted) {
            this.createTask.taskData.calendar_info.extracted = {};
          }
          this.createTask.taskData.calendar_info.extracted.content_type = contentType;

          // 检查当前内容类型是否使用了自定义设置
          const isCustomSettings = this.isUsingCustomTaskSettingsForType(taskSettings, contentType);

          if (!isCustomSettings) {
            // 如果当前类型没有自定义设置，使用原有的继承逻辑
            this.createTask.taskData.taskname = item.title || "";

            // 继承最后一个任务的配置
            if (this.formData.tasklist && this.formData.tasklist.length > 0) {
              const lastTask = this.formData.tasklist[this.formData.tasklist.length - 1];
              this.createTask.taskData.savepath = lastTask.savepath || "";
              this.createTask.taskData.pattern = lastTask.pattern || "";
              this.createTask.taskData.replace = lastTask.replace || "";
              this.createTask.taskData.use_sequence_naming = lastTask.use_sequence_naming || false;
              this.createTask.taskData.use_episode_naming = lastTask.use_episode_naming || false;
              this.createTask.taskData.sequence_naming = lastTask.sequence_naming || "";
              this.createTask.taskData.episode_naming = lastTask.episode_naming || "";
            }

            // 但是对于电视类内容，总是应用电视命名规则
            if (isTvContent) {
              const title = item.title || "";
              const tvInfo = this.extractTvInfo(title);
              // 使用用户设置的电视命名规则，如果没有设置则使用默认值
              const namingRule = taskSettings.tv_naming_rule && taskSettings.tv_naming_rule.trim() !== ""
                ? taskSettings.tv_naming_rule
                : "剧名 - S季数E[]";

              const generatedNamingRule = this.generateTvNamingRule(namingRule, tvInfo.seriesName, tvInfo.season);

              this.createTask.taskData.taskname = tvInfo.seriesName;
              this.createTask.taskData.use_episode_naming = true;
              this.createTask.taskData.episode_naming = generatedNamingRule;
              this.createTask.taskData.pattern = generatedNamingRule; // 同时设置到pattern字段以便模态框显示
              this.createTask.taskData.ignore_extension = taskSettings.tv_ignore_extension !== undefined ? taskSettings.tv_ignore_extension : true; // 应用电视忽略后缀设置
            }

            // 设置其他默认值
            this.createTask.taskData.shareurl = "";
            this.createTask.taskData.enddate = "";
            this.createTask.taskData.runweek = [1, 2, 3, 4, 5, 6, 7];
            this.createTask.taskData.filterwords = "";
            this.createTask.taskData.keep_regex = "";
            this.createTask.taskData.startfid = "";
            this.createTask.taskData.update_subdir = "";

            // 设置默认的插件配置，并应用全局配置
            if (this.formData.task_plugins_config_default) {
              this.createTask.taskData.addition = { ...this.formData.task_plugins_config_default };
              this.applyGlobalPluginConfig(this.createTask.taskData);
            }
            return;
          }

          // 使用自定义设置进行智能填充

          // 提取影片信息
          const title = item.title || "";
          const year = movieData.year || "";

          // 获取对应的配置
          let savePathTemplate = taskSettings.movie_save_path;
          let namingRule = "";
          let useEpisodeNaming = false;

          // 根据内容类型获取对应的配置
          if (contentType === 'tv') {
            savePathTemplate = taskSettings.tv_save_path;
            namingRule = taskSettings.tv_naming_rule;
            useEpisodeNaming = true;
          } else if (contentType === 'anime') {
            savePathTemplate = taskSettings.anime_save_path;
            namingRule = taskSettings.tv_naming_rule;
            useEpisodeNaming = true;
          } else if (contentType === 'variety') {
            savePathTemplate = taskSettings.variety_save_path;
            namingRule = taskSettings.tv_naming_rule;
            useEpisodeNaming = true;
          } else if (contentType === 'documentary') {
            savePathTemplate = taskSettings.documentary_save_path;
            namingRule = taskSettings.tv_naming_rule;
            useEpisodeNaming = true;
          }

          // 处理电影类型
          if (contentType === 'movie') {
            this.createTask.taskData.taskname = title;
            this.createTask.taskData.savepath = this.generateMovieSavePath(savePathTemplate, title, year);

            // 应用电影命名规则
            const movieNamingPattern = taskSettings.movie_naming_pattern && taskSettings.movie_naming_pattern.trim() !== ""
              ? taskSettings.movie_naming_pattern
              : "";
            const movieNamingReplace = taskSettings.movie_naming_replace && taskSettings.movie_naming_replace.trim() !== ""
              ? taskSettings.movie_naming_replace
              : "";

            if (movieNamingPattern && movieNamingReplace) {
              // 生成智能填充的替换表达式
              const generatedReplace = this.generateMovieNamingRule(movieNamingReplace, title, year);
              this.createTask.taskData.pattern = movieNamingPattern;
              this.createTask.taskData.replace = generatedReplace;
            } else {
              this.createTask.taskData.pattern = "";
              this.createTask.taskData.replace = "";
            }

            this.createTask.taskData.use_sequence_naming = false;
            this.createTask.taskData.use_episode_naming = false;
            this.createTask.taskData.sequence_naming = "";
            this.createTask.taskData.episode_naming = "";
          } else {
            // 处理电视类型（剧集、动画、综艺、纪录片）
            const tvInfo = this.extractTvInfo(title);
            this.createTask.taskData.taskname = tvInfo.seriesName;
            this.createTask.taskData.savepath = this.generateTvSavePath(savePathTemplate, tvInfo.seriesName, year, tvInfo.season, tvInfo.isFirstSeason);
            this.createTask.taskData.pattern = "";
            this.createTask.taskData.replace = "";
            this.createTask.taskData.use_sequence_naming = false;
            const generatedNamingRule = this.generateTvNamingRule(namingRule, tvInfo.seriesName, tvInfo.season);

            this.createTask.taskData.use_episode_naming = useEpisodeNaming;
            this.createTask.taskData.sequence_naming = "";
            this.createTask.taskData.episode_naming = generatedNamingRule;
            this.createTask.taskData.pattern = generatedNamingRule; // 同时设置到pattern字段以便模态框显示

            // 只有电视类内容才应用电视忽略后缀设置
            if (useEpisodeNaming) {
              this.createTask.taskData.ignore_extension = taskSettings.tv_ignore_extension !== undefined ? taskSettings.tv_ignore_extension : true;
            } else {
              // 电影类内容保持默认的false
              this.createTask.taskData.ignore_extension = false;
            }
          }

          // 设置其他默认值
          this.createTask.taskData.shareurl = "";
          this.createTask.taskData.enddate = "";
          this.createTask.taskData.runweek = [1, 2, 3, 4, 5, 6, 7];
          this.createTask.taskData.filterwords = "";
          this.createTask.taskData.keep_regex = "";
          this.createTask.taskData.startfid = "";
          this.createTask.taskData.update_subdir = "";

          // 设置默认的插件配置，并应用全局配置
          if (this.formData.task_plugins_config_default) {
            this.createTask.taskData.addition = { ...this.formData.task_plugins_config_default };
            this.applyGlobalPluginConfig(this.createTask.taskData);
          }
        },
        isUsingCustomTaskSettingsForType(taskSettings, contentType) {
          // 检查特定内容类型是否使用了自定义任务设置
          const defaultSettings = {
            movie: "电影目录前缀/片名 (年份)",
            tv: "剧集目录前缀/剧名 (年份)/剧名 - S季数",
            anime: "动画目录前缀/剧名 (年份)/剧名 - S季数",
            variety: "综艺目录前缀/剧名 (年份)/剧名 - S季数",
            documentary: "纪录片目录前缀/剧名 (年份)/剧名 - S季数"
          };

          const settingKeys = {
            movie: 'movie_save_path',
            tv: 'tv_save_path',
            anime: 'anime_save_path',
            variety: 'variety_save_path',
            documentary: 'documentary_save_path'
          };

          const settingKey = settingKeys[contentType];
          if (!settingKey) return false;

          const userValue = taskSettings[settingKey] || "";
          const defaultValue = defaultSettings[contentType];

          // 如果用户设置了非空且与默认值不同的值，则认为是自定义设置
          return userValue && userValue !== defaultValue;
        },
        extractTvInfo(title) {
          // 从标题中提取电视剧信息（剧名、季数等）
          // 复用cleanTaskNameForSearch的逻辑
          if (!title) return { seriesName: '', season: '01', isFirstSeason: true };

          // 清理任务名称中的连续空格和特殊符号
          let cleanedName = title.replace(/\u3000/g, ' ').replace(/\t/g, ' ');
          cleanedName = cleanedName.replace(/\s+/g, ' ').trim();

          // 匹配常见的季数格式（与cleanTaskNameForSearch保持一致）
          const seasonPatterns = [
            /^(.*?)[\s\.\-_]+S(\d+)$/i,  // 黑镜 - S07、折腰.S01、音你而来-S02
            /^(.*?)[\s\.\-_]+Season\s*(\d+)$/i,  // 黑镜 - Season 1
            /^(.*?)\s+S(\d+)$/i,  // 快乐的大人 S02
            /^(.*?)[\s\.\-_]+S(\d+)E\d+$/i,  // 处理 S01E01 格式
            /^(.*?)\s+第\s*(\d+)\s*季$/i,  // 处理 第N季 格式
            /^(.*?)[\s\.\-_]+第\s*(\d+)\s*季$/i,  // 处理 - 第N季 格式
            /^(.*?)\s+第([一二三四五六七八九十零]+)季$/i,  // 处理 第一季、第二季 格式
            /^(.*?)[\s\.\-_]+第([一二三四五六七八九十零]+)季$/i,  // 处理 - 第一季、- 第二季 格式
          ];

          for (const pattern of seasonPatterns) {
            const match = cleanedName.match(pattern);
            if (match) {
              let seriesName = match[1].trim();
              // 去除末尾可能残留的分隔符
              seriesName = seriesName.replace(/[\s\.\-_]+$/, '');

              let seasonNum = match[2];
              // 处理中文数字
              if (isNaN(seasonNum)) {
                const chineseNumbers = {
                  '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
                  '六': 6, '七': 7, '八': 8, '九': 9, '十': 10, '零': 0
                };
                seasonNum = chineseNumbers[seasonNum] || 1;
              }
              seasonNum = parseInt(seasonNum);

              return {
                seriesName: seriesName,
                season: seasonNum.toString().padStart(2, '0'),
                isFirstSeason: seasonNum === 1
              };
            }
          }

          // 如果没有匹配到季数格式，返回原标题作为剧名，默认第一季
          return {
            seriesName: cleanedName,
            season: '01',
            isFirstSeason: true
          };
        },

        // 加载“今日更新”的本地数据，用于指示当日转存的剧集/任务
        async loadTodayUpdatesLocal() {
          try {
            const res = await axios.get('/api/calendar/today_updates_local');
            if (res.data && res.data.success) {
              const items = res.data.data && res.data.data.items ? res.data.data.items : [];
              const byIdentity = Object.create(null);
              const byTask = Object.create(null);
              const byPath = Object.create(null);
              const byShow = Object.create(null);
              const makeKey = (it) => {
                if (it && it.episode_number != null && it.season_number != null) {
                  const s = String(it.season_number).padStart(2, '0');
                  const e = String(it.episode_number).padStart(2, '0');
                  return `S${s}E${e}`;
                }
                if (it && it.air_date) {
                  return `D:${it.air_date}`;
                }
                return null;
              };
              items.forEach(it => {
                const name = String(it?.task_name || '').trim();
                const path = normalizeTaskPath(it?.task_save_path || it?.save_path);
                const identity = taskIdentity(it, path);
                if (identity) byIdentity[identity] = true;
                else if (!name && path) byPath[path] = true;
                else if (name) byTask[name] = true;
                const key = makeKey(it);
                const sname = (it && it.show_name) ? String(it.show_name).trim() : '';
                if (sname && key) {
                  if (!byShow[sname]) byShow[sname] = new Set();
                  byShow[sname].add(key);
                }
              });
              // 将 Set 序列化为对象数组以便 Vue 响应式
              const byShowObj = {};
              Object.keys(byShow).forEach(k => { byShowObj[k] = Array.from(byShow[k]); });
              this.calendar.todayUpdatesByTaskIdentity = byIdentity;
              this.calendar.todayUpdatesByTaskName = byTask;
              this.calendar.todayUpdatesByPath = byPath;
              this.calendar.todayUpdatesByShow = byShowObj;
            }
          } catch (e) {
            // 忽略错误，维持上次数据
          }
        },

        // 判断剧集是否属于“今日更新”的已转存集（按剧名 + SxxExx / 日期 匹配）
        isEpisodeUpdatedToday(episode) {
          try {
            if (!episode) return false;
            const sname = (episode.show_name || '').trim();
            if (!sname) return false;
            const list = this.calendar.todayUpdatesByShow && this.calendar.todayUpdatesByShow[sname];
            if (!list || list.length === 0) return false;
            // 拆分模式：逐集匹配
            const makeKey = (ep) => {
              if (ep && ep.episode_number != null && ep.season_number != null) {
                const s = String(ep.season_number).padStart(2, '0');
                const e = String(ep.episode_number).padStart(2, '0');
                return `S${s}E${e}`;
              }
              if (ep && ep.air_date) return `D:${ep.air_date}`;
              return null;
            };
            if (!episode.is_merged) {
              const key = makeKey(episode);
              if (!key) return false;
              return list.includes(key);
            }
            // 合并模式：任一原始集命中即可
            if (Array.isArray(episode.original_episodes) && episode.original_episodes.length > 0) {
              return episode.original_episodes.some(ep => {
                const key = makeKey({
                  season_number: ep.season_number || episode.season_number,
                  episode_number: ep.episode_number,
                  air_date: ep.air_date || episode.air_date
                });
                return key && list.includes(key);
              });
            }
            // 兜底：用合并后的显示信息尝试一次
            const key = makeKey(episode);
            return key ? list.includes(key) : false;
          } catch (e) { return false; }
        },

        // 判断管理视图中的任务是否有当日更新
        isCalendarTaskUpdatedToday(task) {
          try {
            const name = task && (task.task_name || task.taskname);
            if (!name) return false;
            const path = normalizeTaskPath(task.savepath || task.save_path);
            if (path) {
              const identity = taskIdentity(task, path);
              return !!(this.calendar.todayUpdatesByTaskIdentity?.[identity] || this.calendar.todayUpdatesByPath?.[path]);
            }
            return !!this.calendar.todayUpdatesByTaskName?.[name];
          } catch (e) { return false; }
        },
        generateMovieSavePath(template, title, year) {
          // 生成电影保存路径
          let savePath = template;

          // 替换片名
          savePath = savePath.replace(/片名/g, title);

          // 替换年份
          if (year) {
            savePath = savePath.replace(/年份/g, year);
          } else {
            // 如果没有年份，移除年份相关的括号
            savePath = savePath.replace(/\s*\(年份\)/g, '');
          }

          return savePath;
        },
        generateTvSavePath(template, seriesName, year, season, isFirstSeason) {
          // 生成电视剧保存路径
          let savePath = template;

          // 替换剧名
          savePath = savePath.replace(/剧名/g, seriesName);

          // 替换季数
          savePath = savePath.replace(/季数/g, season);

          // 处理年份：如果不是第一季，忽略年份信息
          if (isFirstSeason && year) {
            savePath = savePath.replace(/年份/g, year);
          } else {
            // 移除年份相关的部分
            savePath = savePath.replace(/\s*\(年份\)\//g, '/');
            savePath = savePath.replace(/\s*\(年份\)/g, '');
          }

          return savePath;
        },
        generateTvNamingRule(template, seriesName, season) {
          // 生成电视剧命名规则
          let namingRule = template;

          // 替换剧名
          namingRule = namingRule.replace(/剧名/g, seriesName);

          // 替换季数
          namingRule = namingRule.replace(/季数/g, season);

          return namingRule;
        },
        generateMovieNamingRule(replaceTemplate, movieTitle, year) {
          // 生成电影命名规则
          let namingRule = replaceTemplate;

          // 替换片名
          namingRule = namingRule.replace(/片名/g, movieTitle);

          // 替换年份
          if (year) {
            namingRule = namingRule.replace(/年份/g, year);
          } else {
            // 如果没有年份，移除包含年份的部分
            namingRule = namingRule.replace(/\s*\(年份\)/g, '');
            namingRule = namingRule.replace(/\s*（年份）/g, '');
          }

          // 注意：正则表达式的反向引用（如\2）保持不变，将在实际重命名时由正则引擎处理

          return namingRule;
        },
        generateCustomFolderPath(taskData) {
          // 根据任务设置生成自定义文件夹路径
          const taskSettings = this.formData.task_settings || {};
          const movieData = this.createTask.movieData;

          if (!movieData) {
            return taskData.taskname; // 如果没有影视数据，使用任务名称
          }

          // 优先使用搜索或创建流程已确定的类型，避免当前榜单分类覆盖它。
          const contentType = this.getDiscoveryContentType({
            content_type: taskData && taskData.content_type
          });

          // 检查是否有自定义路径设置
          let savePathTemplate = '';
          if (contentType === 'tv') {
            savePathTemplate = taskSettings.tv_save_path;
          } else if (contentType === 'anime') {
            savePathTemplate = taskSettings.anime_save_path;
          } else if (contentType === 'variety') {
            savePathTemplate = taskSettings.variety_save_path;
          } else if (contentType === 'documentary') {
            savePathTemplate = taskSettings.documentary_save_path;
          } else if (contentType === 'movie') {
            savePathTemplate = taskSettings.movie_save_path;
          }

          // 如果没有自定义路径设置，使用任务名称
          if (!savePathTemplate || savePathTemplate.trim() === '') {
            return taskData.taskname;
          }

          // 提取相对路径部分（去掉前缀）
          const pathParts = savePathTemplate.split('/');
          let relativePath = '';

          // 找到第一个包含模板变量的部分开始
          for (let i = 0; i < pathParts.length; i++) {
            if (pathParts[i].includes('片名') || pathParts[i].includes('剧名')) {
              relativePath = pathParts.slice(i).join('/');
              break;
            }
          }

          if (!relativePath) {
            return taskData.taskname;
          }

          const title = movieData.title || taskData.taskname;
          const year = movieData.year || '';

          if (contentType === 'movie') {
            // 电影类型：使用generateMovieSavePath的逻辑
            return this.generateMovieSavePath(relativePath, title, year);
          } else {
            // 电视类型：使用generateTvSavePath的逻辑
            const tvInfo = this.extractTvInfo(title);
            return this.generateTvSavePath(relativePath, tvInfo.seriesName, year, tvInfo.season, tvInfo.isFirstSeason);
          }
        },
        extractYearFromCardSubtitle(cardSubtitle) {
          // 从card_subtitle中提取年份
          // 格式: 年份 / 地区 / 类型 / 导演 / 主演
          if (cardSubtitle) {
            const parts = cardSubtitle.split(' / ');
            if (parts.length >= 1 && parts[0]) {
              const yearPart = parts[0].trim();
              // 匹配4位数字年份
              const yearMatch = yearPart.match(/(\d{4})/);
              if (yearMatch) {
                return yearMatch[1];
              }
            }
          }
          return null;
        },
        cancelCreateTask() {
          // 取消创建任务
          $('#createTaskModal').modal('hide');
          this.createTask.movieData = null;
          this.createTask.error = null;
          this.resetCreateTaskShareAuthorState();
          // 重置编辑模式状态
          this.createTask.isEditMode = false;
          this.createTask.editTaskIndex = null;
          // 重置任务数据，使用 newTask 的完整结构
          this.createTask.taskData = { ...this.newTask };
        },
        async confirmCreateTask() {
          // 确认创建任务
          if (this.createTask.loading) return;

          // 验证必填字段
          if (!this.createTask.taskData.taskname.trim()) {
            this.createTask.error = '任务名称不能为空';
            return;
          }
          if (!this.createTask.taskData.shareurl.trim()) {
            this.createTask.error = '分享链接不能为空';
            return;
          }
          if (!this.createTask.taskData.savepath.trim()) {
            this.createTask.error = '保存路径不能为空';
            return;
          }
          if (!this.validateDraftTransferClassification()) return;

          this.createTask.loading = true;
          this.createTask.error = null;

          // 创建新任务
          const newTask = { ...this.createTask.taskData };

          // 应用全局插件配置
          this.applyGlobalPluginConfig(newTask);

          // 处理命名模式
          if (newTask.use_sequence_naming) {
            newTask.pattern = newTask.sequence_naming;
          } else if (newTask.use_episode_naming) {
            newTask.pattern = newTask.episode_naming;
          }

          try {
            await this.applyTaskShareMetadataOnSave(newTask, null, null);
          } catch (e) {
            console.warn('新任务分享元数据写入失败:', e);
          }

          // 添加到任务列表
          if (!this.formData.tasklist) {
            this.formData.tasklist = [];
          }
          this.formData.tasklist.push(newTask);
          this.snapshotTaskShareResourceIds();

          // 保存配置（不显示配置更新消息）
          this.postConfigUpdate()
            .then(response => {
              if (response.data.success) {
                this.configModified = false;
                // 显示任务创建成功消息
                this.showToast('任务创建成功', 'success');
                // 保存成功后更新用户信息
                this.fetchUserInfo();
                // 更新任务列表元数据，确保海报视图能显示TMDB匹配信息
                this.updateTasklistMetadata();
                this.createTask.loading = false;
                this.cancelCreateTask();
              } else {
                // 错误信息使用alert，确保用户看到
                alert(response.data.message);
                this.createTask.loading = false;
              }
            })
            .catch(error => {
              // 错误处理
              alert("保存失败: " + (error.response?.data?.message || error.message || "未知错误"));
              this.createTask.loading = false;
            });
        },
        async confirmEditTask() {
          // 确认编辑任务
          if (this.createTask.loading) return;

          // 验证必填字段
          if (!this.createTask.taskData.taskname.trim()) {
            this.createTask.error = '任务名称不能为空';
            return;
          }
          if (!this.createTask.taskData.shareurl.trim()) {
            this.createTask.error = '分享链接不能为空';
            return;
          }
          if (!this.createTask.taskData.savepath.trim()) {
            this.createTask.error = '保存路径不能为空';
            return;
          }
          if (!this.validateDraftTransferClassification()) return;

          this.createTask.loading = true;
          this.createTask.error = null;

          // 更新任务数据
          const updatedTask = { ...this.createTask.taskData };

          // 应用全局插件配置
          this.applyGlobalPluginConfig(updatedTask);

          // 处理命名模式
          if (updatedTask.use_sequence_naming) {
            updatedTask.pattern = updatedTask.sequence_naming;
          } else if (updatedTask.use_episode_naming) {
            updatedTask.pattern = updatedTask.episode_naming;
          }

          const editIdx = this.createTask.editTaskIndex;
          const prevSnap = (editIdx != null && this._taskShareSnapshot) ? this._taskShareSnapshot[editIdx] : null;
          try {
            const authorName = (this.createTask.shareAuthor && this.createTask.shareAuthor !== '未知' && this.createTask.shareAuthor !== '加载中')
              ? this.createTask.shareAuthor : '';
            await this.applyTaskShareMetadataOnSave(
              updatedTask,
              this.buildPreviousTaskFromSnapshot(prevSnap),
              authorName
            );
          } catch (e) {
            console.warn('编辑任务分享元数据写入失败:', e);
          }

          // 更新任务列表中的任务
          if (editIdx !== null && this.formData.tasklist && this.formData.tasklist[editIdx]) {
            this.formData.tasklist[editIdx] = updatedTask;
          }

          // 保存配置（不显示配置更新消息）
          this.postConfigUpdate()
            .then(response => {
              if (response.data.success) {
                this.configModified = false;
                this.snapshotTaskShareResourceIds();
                // 显示任务编辑成功消息
                this.showToast('任务编辑成功', 'success');
                // 保存成功后更新用户信息
                this.fetchUserInfo();
                // 更新任务列表元数据，确保海报视图能显示TMDB匹配信息
                this.updateTasklistMetadata();
                this.createTask.loading = false;
                this.cancelCreateTask();
              } else {
                // 错误信息使用alert，确保用户看到
                alert(response.data.message);
                this.createTask.loading = false;
              }
            })
            .catch(error => {
              // 错误处理
              alert("保存失败: " + (error.response?.data?.message || error.message || "未知错误"));
              this.createTask.loading = false;
            });
        },
        async confirmEditAndRunTask() {
          // 确认编辑任务并立即运行
          if (this.createTask.loading) return;

          // 复用与编辑验证相同的逻辑
          if (!this.createTask.taskData.taskname.trim()) {
            this.createTask.error = '任务名称不能为空';
            return;
          }
          if (!this.createTask.taskData.shareurl.trim()) {
            this.createTask.error = '分享链接不能为空';
            return;
          }
          if (!this.createTask.taskData.savepath.trim()) {
            this.createTask.error = '保存路径不能为空';
            return;
          }
          if (!this.validateDraftTransferClassification()) return;

          this.createTask.loading = true;
          this.createTask.error = null;

          // 更新任务数据
          const updatedTask = { ...this.createTask.taskData };

          // 应用全局插件配置
          this.applyGlobalPluginConfig(updatedTask);

          // 处理命名模式
          if (updatedTask.use_sequence_naming) {
            updatedTask.pattern = updatedTask.sequence_naming;
          } else if (updatedTask.use_episode_naming) {
            updatedTask.pattern = updatedTask.episode_naming;
          }

          const editIdx = this.createTask.editTaskIndex;
          const prevSnap = (editIdx != null && this._taskShareSnapshot) ? this._taskShareSnapshot[editIdx] : null;
          try {
            const authorName = (this.createTask.shareAuthor && this.createTask.shareAuthor !== '未知' && this.createTask.shareAuthor !== '加载中')
              ? this.createTask.shareAuthor : '';
            await this.applyTaskShareMetadataOnSave(
              updatedTask,
              this.buildPreviousTaskFromSnapshot(prevSnap),
              authorName
            );
          } catch (e) {
            console.warn('编辑任务分享元数据写入失败:', e);
          }

          // 更新任务列表中的任务
          if (editIdx !== null && this.formData.tasklist && this.formData.tasklist[editIdx]) {
            this.formData.tasklist[editIdx] = updatedTask;
          }

          // 保存配置
          this.postConfigUpdate()
            .then(response => {
              if (response.data.success) {
                this.configModified = false;
                this.snapshotTaskShareResourceIds();
                this.showToast('任务编辑成功并开始运行', 'success');
                this.fetchUserInfo();
                this.updateTasklistMetadata();
                const taskIndex = this.createTask.editTaskIndex;
                this.createTask.loading = false;
                this.cancelCreateTask();
                // 稍后运行任务，保证模态框关闭完成
                setTimeout(() => {
                  if (taskIndex !== null && taskIndex >= 0) {
                    this.runScriptNow(taskIndex);
                  }
                }, 300);
              } else {
                alert(response.data.message);
                this.createTask.loading = false;
              }
            })
            .catch(error => {
              alert("保存失败: " + (error.response?.data?.message || error.message || "未知错误"));
              this.createTask.loading = false;
            });
        },
        async confirmCreateAndRunTask() {
          // 确认创建并运行任务
          if (this.createTask.loading) return;

          // 验证必填字段
          if (!this.createTask.taskData.taskname.trim()) {
            this.createTask.error = '任务名称不能为空';
            return;
          }
          if (!this.createTask.taskData.shareurl.trim()) {
            this.createTask.error = '分享链接不能为空';
            return;
          }
          if (!this.createTask.taskData.savepath.trim()) {
            this.createTask.error = '保存路径不能为空';
            return;
          }
          if (!this.validateDraftTransferClassification()) return;

          this.createTask.loading = true;
          this.createTask.error = null;

          // 创建新任务
          const newTask = { ...this.createTask.taskData };

          // 应用全局插件配置
          this.applyGlobalPluginConfig(newTask);

          // 处理命名模式
          if (newTask.use_sequence_naming) {
            newTask.pattern = newTask.sequence_naming;
          } else if (newTask.use_episode_naming) {
            newTask.pattern = newTask.episode_naming;
          }

          try {
            await this.applyTaskShareMetadataOnSave(newTask, null, null);
          } catch (e) {
            console.warn('新任务分享元数据写入失败:', e);
          }

          // 添加到任务列表
          if (!this.formData.tasklist) {
            this.formData.tasklist = [];
          }
          this.formData.tasklist.push(newTask);
          this.snapshotTaskShareResourceIds();

          // 保存配置（不显示配置更新消息）
          this.postConfigUpdate()
            .then(response => {
              if (response.data.success) {
                this.configModified = false;
                // 保存成功后更新用户信息
                this.fetchUserInfo();
                // 更新任务列表元数据，确保海报视图能显示TMDB匹配信息
                this.updateTasklistMetadata();
                // 延迟再次更新，给TMDB匹配更多时间
                this.updateTasklistMetadata(3000);

                // 显示任务创建成功消息
                this.showToast('任务创建成功并开始运行', 'success');
                this.createTask.loading = false;

                // 先关闭创建任务模态框，然后运行新创建的任务
                this.cancelCreateTask();

                // 等待模态框完全关闭后再打开运行日志模态框
                setTimeout(() => {
                  const taskIndex = this.formData.tasklist.length - 1;
                  this.runScriptNow(taskIndex);
                }, 300);
              } else {
                // 错误信息使用alert，确保用户看到
                alert(response.data.message);
                this.createTask.loading = false;
              }
            })
            .catch(error => {
              // 错误处理
              alert("保存失败: " + (error.response?.data?.message || error.message || "未知错误"));
              this.createTask.loading = false;
            });
        },
        confirmCreateRunAndDeleteTask() {
          // 确认创建、运行并删除任务
          if (this.createTask.loading) return;

          // 验证必填字段
          if (!this.createTask.taskData.taskname.trim()) {
            this.createTask.error = '任务名称不能为空';
            return;
          }
          if (!this.createTask.taskData.shareurl.trim()) {
            this.createTask.error = '分享链接不能为空';
            return;
          }
          if (!this.createTask.taskData.savepath.trim()) {
            this.createTask.error = '保存路径不能为空';
            return;
          }
          if (!this.validateDraftTransferClassification()) return;

          this.createTask.loading = true;
          this.createTask.error = null;

          // 创建新任务
          const newTask = { ...this.createTask.taskData };
          // 一次性任务：跳过日历匹配
          newTask.skip_calendar = true;

          // 应用全局插件配置
          this.applyGlobalPluginConfig(newTask);

          // 处理命名模式
          if (newTask.use_sequence_naming) {
            newTask.pattern = newTask.sequence_naming;
          } else if (newTask.use_episode_naming) {
            newTask.pattern = newTask.episode_naming;
          }

          // 添加到任务列表
          if (!this.formData.tasklist) {
            this.formData.tasklist = [];
          }
          this.formData.tasklist.push(newTask);

          // 保存配置（不显示配置更新消息）
          this.postConfigUpdate()
            .then(response => {
              if (response.data.success) {
                this.configModified = false;
                // 保存成功后更新用户信息
                this.fetchUserInfo();

                // 显示任务创建成功消息
                this.showToast('任务创建成功，开始运行并将在完成后自动删除', 'success');
                this.createTask.loading = false;

                // 先关闭创建任务模态框，然后运行新创建的任务
                this.cancelCreateTask();

                // 等待模态框完全关闭后再打开运行日志模态框并运行任务
                setTimeout(async () => {
                  const taskIndex = this.formData.tasklist.length - 1;
                  
                  // 运行任务并等待完成
                  await this.runScriptNowWithCallback(taskIndex, () => {
                    // 任务完成后删除该任务
                    setTimeout(() => {
                      this.removeTaskSilently(taskIndex);
                      this.showToast('一次性任务已完成并自动删除', 'info');
                    }, 1000); // 等待1秒确保任务状态更新
                  });
                }, 300);
              } else {
                // 错误信息使用alert，确保用户看到
                alert(response.data.message);
                this.createTask.loading = false;
              }
            })
            .catch(error => {
              // 错误处理
              alert("保存失败: " + (error.response?.data?.message || error.message || "未知错误"));
              this.createTask.loading = false;
            });
        },
        async runScriptNowWithCallback(task_index, callback) {
          // 运行任务的包装函数，支持完成回调
          let body = {};
          if (task_index != null) {
            const task = taskForWrite(this.formData.tasklist[task_index]);
            delete task.runweek;
            delete task.enddate;
            body = {
              "tasklist": [task],
              "original_index": task_index + 1  // 添加原始索引，从1开始计数
            };
          } else if (this.configModified) {
            if (!confirm('配置已修改但未保存，是否继续运行？')) {
              return;
            }
          }
          $('#logModal').modal('toggle');
          this.modalLoading = true;
          this.run_log = '';
          try {
            // 1. 发送 POST 请求
            const response = await fetch(`/run_script_now`, {
              method: 'POST',
              headers: {
                'Content-Type': 'application/json'
              },
              body: JSON.stringify(body)
            });
            if (!response.ok) {
              throw new Error(`HTTP error! Status: ${response.status}`);
            }
            // 2. 处理 SSE 流
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let partialData = '';
            while (true) {
              const { done, value } = await reader.read();
              if (done) {
                this.modalLoading = false;
                // 运行后刷新数据
                await this.refreshTransferDestinations();
                // 更新已转存数相关数据（后端已清除缓存，确保获取最新数据）
                try {
                  await this.loadTaskLatestInfo();
                  await this.loadTasklistMetadata();
                } catch (e) {
                  console.warn('更新已转存数数据失败:', e);
                }
                // 调用完成回调
                if (callback) callback();
                break;
              }
              partialData += decoder.decode(value);
              const lines = partialData.split('\n').filter(line => line.trim() !== '');
              for (const line of lines) {
                if (line.startsWith('data:')) {
                  const eventData = line.substring(5).trim();
                  if (eventData === '[DONE]') {
                    this.modalLoading = false;
                    await this.refreshTransferDestinations();
                    // 更新已转存数相关数据（后端已清除缓存，确保获取最新数据）
                    try {
                      await this.loadTaskLatestInfo();
                      await this.loadTasklistMetadata();
                    } catch (e) {
                      console.warn('更新已转存数数据失败:', e);
                    }
                    // 调用完成回调
                    if (callback) callback();
                    return;
                  }
                  // 日志级别标记着色（[ERROR]/[WARNING]/[SUCCESS]/[INFO]）
                  this.run_log += eventData
                    .replace(/\[(ERROR|CRITICAL|FATAL)\]/g, '<span class="log-error">[$1]</span>')
                    .replace(/\[(WARNING|WARN)\]/g, '<span class="log-warning">[$1]</span>')
                    .replace(/\[(SUCCESS|OK)\]/g, '<span class="log-success">[$1]</span>')
                    .replace(/\[(INFO|DEBUG|DEBUG2)\]/g, '<span class="log-info">[$1]</span>') + '\n';
                  // 在更新 run_log 后将滚动条滚动到底部
                  this.$nextTick(() => {
                    const modalBody = document.querySelector('.modal-body');
                    modalBody.scrollTop = modalBody.scrollHeight;
                  });
                }
              }
              partialData = '';
            }
          } catch (error) {
            this.modalLoading = false;
            // 即使出错也调用回调
            if (callback) callback();
          }
        },
        removeTaskSilently(index) {
          // 静默删除任务，不显示确认对话框
          if (index >= 0 && index < this.formData.tasklist.length) {
            const task = this.formData.tasklist[index];
            const taskName = task.taskname || task.task_name;
            // 一次性任务（skip_calendar）不做日历清理，直接删除并保存
            if (task.skip_calendar === true) {
              this.finalizeTaskRemoval(index);
              return;
            }
            // 非一次性任务：删除前执行清理
            axios.post('/api/calendar/purge_by_task', { task_name: taskName, save_path: task.savepath || task.save_path || '' })
              .then(() => {
                this.finalizeTaskRemoval(index);
              })
              .catch(() => {
                this.finalizeTaskRemoval(index);
              });
          }
        },
        openCreateTaskDatePicker() {
          // 打开创建任务的日期选择器
          if (this.$refs.createTaskEnddate) {
            this.$refs.createTaskEnddate.showPicker();
          }
        },
        
        // 添加日历页面窗口大小变化监听器
        addCalendarResizeListener() {
          // 移除之前的监听器（如果存在）
          if (this.calendarResizeHandler) {
            window.removeEventListener('resize', this.calendarResizeHandler);
          }
          
          // 创建新的监听器
          this.calendarResizeHandler = this.debounce(() => {
            if (this.activeTab === 'calendar') {
              if (this.calendar.viewMode === 'poster' && !this.calendar.manageMode) {
                this.updateWeekDates();
              }
              // 管理模式下仅触发布局tick，使用相同的列计算逻辑
              if (this.calendar.manageMode) {
                this.calendar.layoutTick = Date.now();
              }
            }
          }, 300); // 300ms防抖
          
          // 添加监听器
          window.addEventListener('resize', this.calendarResizeHandler);
        },
        
        // 防抖函数
        debounce(func, wait) {
          let timeout;
          return function executedFunction(...args) {
            const context = this;
            const later = () => {
              clearTimeout(timeout);
              func.apply(context, args);
            };
            clearTimeout(timeout);
            timeout = setTimeout(later, wait);
          };
        },
        
        // 获取追剧日历页面的可用宽度（排除侧边栏）
        getCalendarAvailableWidth() {
          // 优先直接测量主内容区域（当前激活的 glass-tab）的实际宽度，
          // 比窗口估算更准确（估算值与 page-width 模式的 CSS max-width 易失配，导致列数虚高）
          try {
            const tab = document.querySelector('.glass-tab');
            if (tab) {
              const width = tab.getBoundingClientRect().width - 40; // 减去 tab 左右内边距（20px×2）
              return Math.max(width, 300);
            }
          } catch (e) {}
          const windowWidth = window.innerWidth || document.documentElement.clientWidth;
          
          // 移动设备（小屏幕）
          if (windowWidth < 768) {
            // 移动设备下侧边栏会折叠，主内容区域占满宽度
            return windowWidth - 20; // 减去左右边距
          }
          
          // 桌面设备（大屏幕）
          let sidebarWidth = 184; // 默认展开状态宽度
          
          // 如果侧边栏已折叠
          if (this.sidebarCollapsed) {
            sidebarWidth = 54; // 折叠状态宽度
          }
          
          // 计算主内容区域可用宽度
          const availableWidth = windowWidth - sidebarWidth - 20; // 减去侧边栏宽度和左右边距
          
          // 根据页面宽度模式应用最大宽度上限，避免中/窄模式下超限
          // 对应 CSS: .page-width-narrow/.page-width-medium/.page-width-wide 的 container-fluid max-width
          let maxContentWidth;
          if (this.pageWidthMode === 'narrow') {
            maxContentWidth = 1000; // 与 CSS 保持一致
          } else if (this.pageWidthMode === 'medium') {
            maxContentWidth = 1280; // 与 CSS 保持一致
          } else {
            maxContentWidth = 2160; // 宽模式上限
          }
          // 主内容区域在 Bootstrap 栅格中通常占 10/12 宽度（col-md-10 col-lg-10），需要按比例折算
          // 这里以可视窗口宽度估算容器宽度并取上限，再减去侧边栏与边距后作为可用宽度
          const containerMaxWidth = Math.min(windowWidth, maxContentWidth);
          const maxAvailableByMode = containerMaxWidth - sidebarWidth - 20;
          const boundedWidth = Math.min(availableWidth, maxAvailableByMode);
          
          return Math.max(boundedWidth, 300); // 确保最小可用宽度为300px
        },
        
        // 格式化日期为YYYY-MM-DD格式（使用本地时间）
        formatDateToYYYYMMDD(date) {
          const year = date.getFullYear();
          const month = (date.getMonth() + 1).toString().padStart(2, '0');
          const day = date.getDate().toString().padStart(2, '0');
          return `${year}-${month}-${day}`;
        }
      },
      mounted() {
        this.applyTheme();
        this.fetchData();
        this.checkNewVersion();
        this.fetchUserInfo(); // 获取用户信息

        // PWA：注册 Service Worker，并订阅安装/离线/更新状态变化
        this._pwaDestroy = initPwa((state) => {
          this.pwa = { ...this.pwa, ...state };
        });

        // 移动端抽屉指示：同步手柄状态，并启用点击之外的手势开合
        this._sidebarDrawerCleanup = initSidebarDrawer();

        // 首屏渲染后再后台加载拼音库，避免 316KB 脚本阻塞交互；库就绪后排序自动重算
        if (typeof pinyinPro === 'undefined') {
          const startPinyinLoad = () => { this.ensurePinyinPro(); };
          if (window.requestIdleCallback) {
            window.requestIdleCallback(startPinyinLoad, { timeout: 2000 });
          } else {
            setTimeout(startPinyinLoad, 300);
          }
        }
        
        // 添加模态框关闭事件监听
        $('#fileSelectModal').on('hidden.bs.modal', () => {
          this.fileSelect.selectedFiles = [];
          this.fileSelect.lastSelectedFileIndex = -1;
          this.fileSelect.renameScopeFileIds = null;
          this.fileSelect.previewFolderId = null;
          this.fileSelectTotalHover = false;
          // 重置移动模式相关参数
          this.fileSelect.moveMode = false;
          this.fileSelect.moveFileIds = [];
          // 重置选择解压目标文件夹模式
          this.fileManager.extract.selectExtractFolderMode = false;
          // 重置z-index
          document.getElementById('fileSelectModal').style.zIndex = '';
          
          // 修复滚动问题：如果创建任务模态框仍然打开，确保其可以正常滚动
          const createTaskModal = document.getElementById('createTaskModal');
          if (createTaskModal && createTaskModal.classList.contains('show')) {
            // 确保 body 保持 modal-open 类和 overflow: hidden，防止背景滚动
            if (!document.body.classList.contains('modal-open')) {
              document.body.classList.add('modal-open');
            }
            // 确保 body 的 overflow 样式正确
            const bodyStyle = window.getComputedStyle(document.body);
            if (bodyStyle.overflow !== 'hidden') {
              document.body.style.overflow = 'hidden';
            }
            // 确保创建任务模态框的 modal-body 可以滚动
            const modalBody = createTaskModal.querySelector('.modal-body');
            if (modalBody) {
              // 强制重新计算滚动能力
              modalBody.style.overflowY = 'auto';
              // 触发重排，确保滚动能力生效
              void modalBody.offsetHeight;
            }
          }
        });

        // 创建任务弹窗关闭时（含点 X）清空残留分享者，避免下次创建误用旧昵称
        $('#createTaskModal').on('hidden.bs.modal', () => {
          if (!this.createTask.isEditMode) {
            this.resetCreateTaskShareAuthorState();
          }
        });
        
        // 检查本地存储中的标签页状态
        const savedTab = localStorage.getItem('quarkAutoSave_activeTab');
        if (savedTab) {
          this.activeTab = savedTab;
        }
        // 窄屏没有追剧日历入口：上次在桌面上记住的 calendar 会让移动端落到打不开的页面，
        // 这里改记成总览，避免每次进来都白屏一次
        if (this.activeTab === 'calendar' && typeof window !== 'undefined' && window.innerWidth <= 767.98) {
          this.activeTab = 'overview';
          try {
            localStorage.setItem('quarkAutoSave_activeTab', 'overview');
          } catch (e) {}
        }
        
        // 首屏初始化总览页数据：默认或上次记忆的标签为总览时，
        // 立即生成问候语并加载转存统计，否则首次进入问候语为空、转存动态全为 0
        this.updateOverviewGreeting();
        if (this.activeTab === 'overview') {
          this.loadOverviewTransferStats();
        } else {
          // 无论落在哪个标签页都先把「待处理」统计取回来（纯本地 DB，毫秒级）：
          // 这样失败通知后打开网页，切到总览即可立刻看到数字，
          // 不必再切一次任务列表触发验链后才加载出来。
          this.loadOverviewTaskStats(false);
        }
        // 定时检测时段变化（早/午/晚），页面长时间停留时问候语自动刷新；
        // updateOverviewGreeting 在时段未变化时直接返回，开销可忽略
        this._overviewGreetingTimer = setInterval(() => {
          this.updateOverviewGreeting();
        }, 60 * 1000);
        
        // 从本地存储中恢复侧边栏折叠状态
        const savedSidebarState = localStorage.getItem('quarkAutoSave_sidebarCollapsed');
        if (savedSidebarState) {
          this.sidebarCollapsed = savedSidebarState === 'true';
        }
        
        // 从本地存储中恢复用户设置的每页记录数
        this.restoreHistoryPageSizeFromStorage();
        this.restoreFileManagerPageSizeFromStorage();
        
        // 从本地存储中恢复页面宽度设置
        const savedPageWidthMode = localStorage.getItem('quarkAutoSave_pageWidthMode');
        if (savedPageWidthMode) {
          this.pageWidthMode = savedPageWidthMode;
          document.body.classList.add('page-width-' + this.pageWidthMode);
        } else {
          // 默认使用中等宽度
          document.body.classList.add('page-width-medium');
        }
        
        $('[data-toggle="tooltip"]').tooltip();
        document.addEventListener('keydown', this.handleKeyDown);
        // 全局点击事件：统一各注册一次（此前存在重复注册，每次点击都会重复执行处理函数）
        document.addEventListener('click', this.handleDocClickHideSuggestions);
        document.addEventListener('click', this.handleOutsideClick);
        document.addEventListener('click', this.handleModalOutsideClick);
        document.addEventListener('click', this.handleFileManagerOutsideClick);
        document.addEventListener('click', this.handleRenameOutsideClick);
        
        // 添加模态框关闭事件监听，清空选中文件列表
        $('#fileSelectModal').on('hidden.bs.modal', () => {
          this.fileSelect.selectedFiles = [];
          this.fileSelect.lastSelectedFileIndex = -1;
          this.fileSelect.renameScopeFileIds = null;
          this.fileSelect.previewFolderId = null;
          this.fileSelectTotalHover = false;
          // 重置移动模式相关参数
          this.fileSelect.moveMode = false;
          this.fileSelect.moveFileIds = [];
          // 重置选择解压目标文件夹模式
          this.fileManager.extract.selectExtractFolderMode = false;
          // 重置z-index
          document.getElementById('fileSelectModal').style.zIndex = '';
          
          // 修复滚动问题：如果创建任务模态框仍然打开，确保其可以正常滚动
          const createTaskModal = document.getElementById('createTaskModal');
          if (createTaskModal && createTaskModal.classList.contains('show')) {
            // 确保 body 保持 modal-open 类和 overflow: hidden，防止背景滚动
            if (!document.body.classList.contains('modal-open')) {
              document.body.classList.add('modal-open');
            }
            // 确保 body 的 overflow 样式正确
            const bodyStyle = window.getComputedStyle(document.body);
            if (bodyStyle.overflow !== 'hidden') {
              document.body.style.overflow = 'hidden';
            }
            // 确保创建任务模态框的 modal-body 可以滚动
            const modalBody = createTaskModal.querySelector('.modal-body');
            if (modalBody) {
              // 强制重新计算滚动能力
              modalBody.style.overflowY = 'auto';
              // 触发重排，确保滚动能力生效
              void modalBody.offsetHeight;
            }
          }
        });
        
        window.addEventListener('beforeunload', this.handleBeforeUnload);
        
        // 监听模态框显示事件，检查滚动条状态
        $('#fileSelectModal').on('shown.bs.modal', this.checkPreviewScrollbar);
        // 监听窗口大小改变，重新检查滚动条状态
        window.addEventListener('resize', this.checkPreviewScrollbar);
        // 自动分页：监听窗口高度变化并实时重算
        this.setupAutoPageSizeResizeListener();
        
        // 初始化时检查所有任务的命名模式
        setTimeout(() => {
          if (this.formData.tasklist && this.formData.tasklist.length > 0) {
            this.formData.tasklist.forEach(task => {
              // 检查现有的顺序命名设置
              if (task.use_sequence_naming && task.sequence_naming) {
                // 已经设置过顺序命名的，将顺序命名模式转换为匹配表达式
                if (!task.pattern || task._pattern_backup) {
                  task.pattern = task.sequence_naming;
                }
              } else if (task.use_episode_naming && task.episode_naming) {
                // 已经设置过剧集命名的，将剧集命名模式转换为匹配表达式
                if (!task.pattern || task._pattern_backup) {
                  task.pattern = task.episode_naming;
                }
              } else {
                // 检测是否包含顺序命名或剧集命名模式
                this.detectNamingMode(task);
              }
            });
          }
          
          // 确保剧集识别模式字段存在（但不自动添加默认规则）
          if (!this.formData.episode_patterns) {
            this.formData.episode_patterns = [];
          }
          // 确保电视节目任务识别关键词字段存在（默认留空）
          if (!Array.isArray(this.formData.tv_show_keywords)) {
            this.formData.tv_show_keywords = [];
          }
          
          // 如果当前标签是历史记录，则加载历史记录
          if (this.activeTab === 'history') {
            this.loadHistoryRecords();
            // 加载所有任务名称用于筛选
            this.loadAllTaskNames();
          }
          
          // 初始化影视发现页面的选择状态
          this.initializeDiscoverySelection();

          // 如果当前是影视发现页面，加载榜单数据
          if (this.activeTab === 'discovery') {
            this.loadDiscoveryData();
          }
          
        // 如果当前是追剧日历页面，加载日历数据
        if (this.activeTab === 'calendar') {
          this.loadCalendarData();
        }
        
        // 如果当前是任务列表页面，加载数据并启动后台监听
        if (this.activeTab === 'tasklist') {
          // 并行加载数据，提高加载速度
          Promise.all([
            this.loadTaskLatestInfo().catch(err => {
              console.warn('加载任务最新信息失败:', err);
            }),
            this.loadTasklistMetadata().catch(err => {
              console.warn('加载任务列表元数据失败:', err);
            })
          ]).finally(() => {
            // 数据加载完成后启动后台监听，再检查未完成任务的分享链接
            this.startTasklistAutoWatch();
            this.checkShareUrlStatus();
          });
        }
        }, 500);
        this.$nextTick(function() {
          this.updateJumpPageInputWidth('history', this.gotoPage);
          this.updateJumpPageInputWidth('fileManager', this.fileManager.gotoPage);
        });
      },
      beforeUnmount() {
        window.removeEventListener('beforeunload', this.handleBeforeUnload);
        // 注销 PWA 事件监听（Service Worker 本身继续在后台工作）
        if (this._pwaDestroy) {
          this._pwaDestroy();
          this._pwaDestroy = null;
        }
        // 清理移动端抽屉手势监听
        if (this._sidebarDrawerCleanup) {
          this._sidebarDrawerCleanup();
          this._sidebarDrawerCleanup = null;
        }
        // 清理总览问候语时段检测定时器
        if (this._overviewGreetingTimer) {
          clearInterval(this._overviewGreetingTimer);
          this._overviewGreetingTimer = null;
        }
        // 清理换链自动重跑的兜底轮询
        if (this._fixedTaskWatchTimer) {
          clearInterval(this._fixedTaskWatchTimer);
          this._fixedTaskWatchTimer = null;
        }
        // 移除点击事件监听器
        document.removeEventListener('click', this.handleOutsideClick);
        document.removeEventListener('click', this.handleRenameOutsideClick);
        this.teardownAutoPageSizeResizeListener();
        
        // 移除日历页面resize监听器
        if (this.calendarResizeHandler) {
          window.removeEventListener('resize', this.calendarResizeHandler);
        }
        
        // 停止任务列表后台监听
        this.stopTasklistAutoWatch();

        // 停止运行日志轮询并移除可见性监听器
        this.stopRuntimeLogPolling();
      }
    };
