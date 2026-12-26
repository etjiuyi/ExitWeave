// 深浅切换（墨夜金为深色，浅色占位）
(() => {
  const saved = localStorage.getItem('exitweave-theme');
  if (saved === 'light' || saved === 'dark') document.documentElement.dataset.theme = saved;
  document.addEventListener('DOMContentLoaded', () => {
    const btn = document.getElementById('theme-toggle');
    if (!btn) return;
    btn.addEventListener('click', () => {
      const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
      document.documentElement.dataset.theme = next;
      localStorage.setItem('exitweave-theme', next);
    });
  });
})();

const state = {
  token: sessionStorage.getItem('exitweave-token') || '',
  nodes: [],
  data: null,
  shown: false,
  dialogOpener: null,
  pendingAction: null,
  credentialData: null,
  selectedSlot: Number(sessionStorage.getItem('exitweave-selected-slot')) || 1,
  connectionRequest: readConnectionRequest(),
};

function readConnectionRequest() {
  try {
    const pending = JSON.parse(sessionStorage.getItem('exitweave-connection-request') || 'null');
    return pending && typeof pending.request_id === 'string' && typeof pending.node_id === 'string'
      ? pending : null;
  } catch {
    sessionStorage.removeItem('exitweave-connection-request');
    return null;
  }
}

const $ = (id) => document.getElementById(id);
const labels = {
  residential: '家宽住宅',
  mobile: '移动宽带',
  hosting: '机房',
  unknown: '未知',
};
const riskLabels = { low: '低风险', medium: '中风险', high: '高风险', unknown: '风险未知' };
// 节点名称：来源有哪层显示哪层（国家·省/州·市），缺失不编造；地名统一中文，查不到保留原文。
const placeZh = {
  // 日本
  Tokyo: '东京', Osaka: '大阪', Kyoto: '京都', Nagoya: '名古屋', Yokohama: '横滨',
  Kobe: '神户', Fukuoka: '福冈', Sapporo: '札幌', Sendai: '仙台', Hiroshima: '广岛',
  Chiba: '千叶', Saitama: '埼玉', Kanagawa: '神奈川', Aichi: '爱知', Hokkaido: '北海道',
  Okinawa: '冲绳', Shizuoka: '静冈', Niigata: '新潟', Nagano: '长野', Gifu: '岐阜',
  Mie: '三重', Shiga: '滋贺', Nara: '奈良', Wakayama: '和歌山', Okayama: '冈山',
  Kagoshima: '鹿儿岛', Kumamoto: '熊本', Miyazaki: '宫崎', Ehime: '爱媛', Kagawa: '香川',
  Tokushima: '德岛', Kochi: '高知', Yamaguchi: '山口', Shimane: '岛根', Tottori: '鸟取',
  Toyama: '富山', Ishikawa: '石川', Fukui: '福井', Yamanashi: '山梨', Gunma: '群马',
  Tochigi: '栃木', Ibaraki: '茨城', Fukushima: '福岛', Yamagata: '山形', Akita: '秋田',
  Iwate: '岩手', Aomori: '青森', Saga: '佐贺', Nagasaki: '长崎', Oita: '大分',
  Kawasaki: '川崎', Kitakyushu: '北九州', Sakai: '堺', Hamamatsu: '滨松',
  // 韩国
  Seoul: '首尔', Busan: '釜山', Incheon: '仁川', Daegu: '大邱', Daejeon: '大田',
  Gwangju: '光州', Ulsan: '蔚山', Sejong: '世宗', Gyeonggi: '京畿', Gangwon: '江原',
  'North Chungcheong': '忠清北道', 'South Chungcheong': '忠清南道',
  'North Jeolla': '全罗北道', 'South Jeolla': '全罗南道',
  'North Gyeongsang': '庆尚北道', 'South Gyeongsang': '庆尚南道', Jeju: '济州',
  Suwon: '水原', Seongnam: '城南', Goyang: '高阳', Yongin: '龙仁', Bucheon: '富川',
  Ansan: '安山', Anyang: '安养', Cheongju: '清州', Jeonju: '全州', Cheonan: '天安',
  // 中国港台
  Taipei: '台北', 'New Taipei': '新北', Taoyuan: '桃园', Taichung: '台中', Tainan: '台南',
  Kaohsiung: '高雄', Hsinchu: '新竹', Keelung: '基隆', Chiayi: '嘉义', Changhua: '彰化',
  'Hong Kong': '香港', Macau: '澳门', Macao: '澳门',
  Beijing: '北京', Shanghai: '上海', Guangzhou: '广州', Shenzhen: '深圳', Chengdu: '成都',
  Chongqing: '重庆', Wuhan: '武汉', Xian: '西安', "Xi'an": '西安', Nanjing: '南京',
  Hangzhou: '杭州', Tianjin: '天津', Suzhou: '苏州', Changsha: '长沙', Zhengzhou: '郑州',
  Qingdao: '青岛', Dalian: '大连', Xiamen: '厦门', Kunming: '昆明', Harbin: '哈尔滨',
  // 美国州
  California: '加利福尼亚', Texas: '得克萨斯', Florida: '佛罗里达', 'New York': '纽约',
  Washington: '华盛顿', Oregon: '俄勒冈', Nevada: '内华达', Arizona: '亚利桑那',
  Colorado: '科罗拉多', Illinois: '伊利诺伊', Ohio: '俄亥俄', Georgia: '佐治亚',
  'North Carolina': '北卡罗来纳', 'South Carolina': '南卡罗来纳', Michigan: '密歇根',
  Pennsylvania: '宾夕法尼亚', Virginia: '弗吉尼亚', 'West Virginia': '西弗吉尼亚',
  Massachusetts: '马萨诸塞', 'New Jersey': '新泽西', Maryland: '马里兰',
  Minnesota: '明尼苏达', Wisconsin: '威斯康星', Missouri: '密苏里', Tennessee: '田纳西',
  Indiana: '印第安纳', Alabama: '阿拉巴马', Louisiana: '路易斯安那', Kentucky: '肯塔基',
  Oklahoma: '俄克拉何马', Connecticut: '康涅狄格', Utah: '犹他', Iowa: '艾奥瓦',
  Arkansas: '阿肯色', Mississippi: '密西西比', Kansas: '堪萨斯', Nebraska: '内布拉斯加',
  Idaho: '爱达荷', Hawaii: '夏威夷', Maine: '缅因', 'New Hampshire': '新罕布什尔',
  'Rhode Island': '罗得岛', Montana: '蒙大拿', Delaware: '特拉华', 'South Dakota': '南达科他',
  'North Dakota': '北达科他', Alaska: '阿拉斯加', Vermont: '佛蒙特', Wyoming: '怀俄明',
  'New Mexico': '新墨西哥', 'District of Columbia': '哥伦比亚特区',
  // 美国城市
  'Los Angeles': '洛杉矶', 'San Francisco': '旧金山', 'San Jose': '圣何塞',
  'San Diego': '圣迭戈', Seattle: '西雅图', Portland: '波特兰', Phoenix: '菲尼克斯',
  'Las Vegas': '拉斯维加斯', Denver: '丹佛', Chicago: '芝加哥', Houston: '休斯敦',
  Dallas: '达拉斯', Austin: '奥斯汀', 'San Antonio': '圣安东尼奥', Miami: '迈阿密',
  Orlando: '奥兰多', Tampa: '坦帕', Atlanta: '亚特兰大', Boston: '波士顿',
  Philadelphia: '费城', Pittsburgh: '匹兹堡', Detroit: '底特律', Minneapolis: '明尼阿波利斯',
  'Kansas City': '堪萨斯城', 'St. Louis': '圣路易斯', 'Saint Louis': '圣路易斯',
  Nashville: '纳什维尔', Memphis: '孟菲斯', Charlotte: '夏洛特', Raleigh: '罗利',
  Columbus: '哥伦布', Cleveland: '克利夫兰', Cincinnati: '辛辛那提', Indianapolis: '印第安纳波利斯',
  Milwaukee: '密尔沃基', 'Salt Lake City': '盐湖城', 'Oklahoma City': '俄克拉何马城',
  'New Orleans': '新奥尔良', Baltimore: '巴尔的摩', Richmond: '里士满', Buffalo: '布法罗',
  Rochester: '罗切斯特', Hartford: '哈特福德', 'Virginia Beach': '弗吉尼亚海滩',
  Sacramento: '萨克拉门托', Fresno: '弗雷斯诺', Oakland: '奥克兰', Riverside: '河滨',
  'Santa Clara': '圣克拉拉', Fremont: '弗里蒙特', Irvine: '欧文', Pasadena: '帕萨迪纳',
  // 加拿大
  Ontario: '安大略', Quebec: '魁北克', 'British Columbia': '不列颠哥伦比亚', Alberta: '艾伯塔',
  Manitoba: '曼尼托巴', Saskatchewan: '萨斯喀彻温', Toronto: '多伦多', Montreal: '蒙特利尔',
  Vancouver: '温哥华', Calgary: '卡尔加里', Edmonton: '埃德蒙顿', Ottawa: '渥太华',
  Winnipeg: '温尼伯', 'Quebec City': '魁北克城', Hamilton: '哈密尔顿', Victoria: '维多利亚',
  // 欧洲
  London: '伦敦', England: '英格兰', Scotland: '苏格兰', Wales: '威尔士',
  Manchester: '曼彻斯特', Birmingham: '伯明翰', Leeds: '利兹', Glasgow: '格拉斯哥',
  Edinburgh: '爱丁堡', Liverpool: '利物浦', Bristol: '布里斯托尔', Cardiff: '卡迪夫',
  Paris: '巴黎', 'Ile-de-France': '法兰西岛', 'Île-de-France': '法兰西岛', Marseille: '马赛',
  Lyon: '里昂', Toulouse: '图卢兹', Nice: '尼斯', Nantes: '南特', Strasbourg: '斯特拉斯堡',
  Berlin: '柏林', Bavaria: '巴伐利亚', Munich: '慕尼黑', Hamburg: '汉堡', Frankfurt: '法兰克福',
  'Frankfurt am Main': '法兰克福', Cologne: '科隆', Stuttgart: '斯图加特', Dusseldorf: '杜塞尔多夫',
  'Düsseldorf': '杜塞尔多夫', Dortmund: '多特蒙德', Essen: '埃森', Leipzig: '莱比锡',
  Dresden: '德累斯顿', Hanover: '汉诺威', Hannover: '汉诺威', Nuremberg: '纽伦堡',
  Amsterdam: '阿姆斯特丹', 'North Holland': '北荷兰', 'South Holland': '南荷兰',
  Rotterdam: '鹿特丹', 'The Hague': '海牙', Utrecht: '乌得勒支', Eindhoven: '埃因霍温',
  Brussels: '布鲁塞尔', Antwerp: '安特卫普', Ghent: '根特',
  Zurich: '苏黎世', 'Zürich': '苏黎世', Geneva: '日内瓦', Bern: '伯尔尼', Basel: '巴塞尔',
  Vienna: '维也纳', Salzburg: '萨尔茨堡', Graz: '格拉茨',
  Madrid: '马德里', Catalonia: '加泰罗尼亚', Barcelona: '巴塞罗那', Valencia: '瓦伦西亚',
  Seville: '塞维利亚', Bilbao: '毕尔巴鄂', Malaga: '马拉加', 'Málaga': '马拉加',
  Rome: '罗马', Lombardy: '伦巴第', Milan: '米兰', Naples: '那不勒斯', Turin: '都灵',
  Florence: '佛罗伦萨', Bologna: '博洛尼亚', Venice: '威尼斯',
  Lisbon: '里斯本', Porto: '波尔图', Dublin: '都柏林', Cork: '科克',
  Stockholm: '斯德哥尔摩', Gothenburg: '哥德堡', Malmo: '马尔默', 'Malmö': '马尔默',
  Oslo: '奥斯陆', Bergen: '卑尔根', Copenhagen: '哥本哈根', Aarhus: '奥胡斯',
  Helsinki: '赫尔辛基', Espoo: '埃斯波', Tampere: '坦佩雷', Reykjavik: '雷克雅未克',
  Warsaw: '华沙', Krakow: '克拉科夫', 'Kraków': '克拉科夫', Gdansk: '格但斯克',
  Prague: '布拉格', Brno: '布尔诺', Budapest: '布达佩斯', Bucharest: '布加勒斯特',
  Sofia: '索非亚', Athens: '雅典', Thessaloniki: '塞萨洛尼基', Zagreb: '萨格勒布',
  Belgrade: '贝尔格莱德', Bratislava: '布拉迪斯拉发', Ljubljana: '卢布尔雅那',
  Tallinn: '塔林', Riga: '里加', Vilnius: '维尔纽斯', Kyiv: '基辅', Kiev: '基辅',
  Moscow: '莫斯科', 'Saint Petersburg': '圣彼得堡', 'St Petersburg': '圣彼得堡',
  Istanbul: '伊斯坦布尔', Ankara: '安卡拉', Izmir: '伊兹密尔',
  // 亚太其他
  Singapore: '新加坡', 'Kuala Lumpur': '吉隆坡', Selangor: '雪兰莪', Penang: '槟城',
  Bangkok: '曼谷', 'Chiang Mai': '清迈', Phuket: '普吉', Jakarta: '雅加达', Surabaya: '泗水',
  Manila: '马尼拉', Cebu: '宿务', 'Ho Chi Minh City': '胡志明市', Hanoi: '河内',
  'Da Nang': '岘港', Mumbai: '孟买', Maharashtra: '马哈拉施特拉', Delhi: '德里',
  'New Delhi': '新德里', Bengaluru: '班加罗尔', Bangalore: '班加罗尔', Chennai: '金奈',
  Hyderabad: '海得拉巴', Pune: '浦那', Kolkata: '加尔各答', Ahmedabad: '艾哈迈达巴德',
  Karachi: '卡拉奇', Lahore: '拉合尔', Islamabad: '伊斯兰堡', Dhaka: '达卡',
  Colombo: '科伦坡', Kathmandu: '加德满都', Yangon: '仰光', Phnom: '金边',
  'Phnom Penh': '金边', Vientiane: '万象', Ulaanbaatar: '乌兰巴托',
  Sydney: '悉尼', 'New South Wales': '新南威尔士', Melbourne: '墨尔本',
  Brisbane: '布里斯班', Queensland: '昆士兰', Perth: '珀斯', 'Western Australia': '西澳大利亚',
  Adelaide: '阿德莱德', 'South Australia': '南澳大利亚', Canberra: '堪培拉',
  Hobart: '霍巴特', Tasmania: '塔斯马尼亚', Auckland: '奥克兰', Wellington: '惠灵顿',
  Christchurch: '基督城',
  // 中东/拉美/非洲
  Dubai: '迪拜', 'Abu Dhabi': '阿布扎比', Doha: '多哈', Riyadh: '利雅得', Jeddah: '吉达',
  'Tel Aviv': '特拉维夫', Jerusalem: '耶路撒冷', Cairo: '开罗', Johannesburg: '约翰内斯堡',
  'Cape Town': '开普敦', Lagos: '拉各斯', Nairobi: '内罗毕', Casablanca: '卡萨布兰卡',
  'Sao Paulo': '圣保罗', 'São Paulo': '圣保罗', 'Rio de Janeiro': '里约热内卢',
  Brasilia: '巴西利亚', 'Brasília': '巴西利亚', 'Buenos Aires': '布宜诺斯艾利斯',
  Santiago: '圣地亚哥', Lima: '利马', Bogota: '波哥大', 'Bogotá': '波哥大',
  'Mexico City': '墨西哥城', Guadalajara: '瓜达拉哈拉', Monterrey: '蒙特雷',
};
function zhPlace(part) {
  const raw = String(part || '').trim();
  if (!raw || /[\u4e00-\u9fff]/.test(raw)) return raw;
  const stripped = raw.replace(/\s+(Prefecture|Province|State|City|Region|County|District)$/i, '').trim();
  return placeZh[raw] || placeZh[stripped] || raw;
}
function placeName(x) {
  if (!x) return '';
  const parts = String(x.location || '').split(' · ').map((v) => v.trim()).filter(Boolean);
  if (parts.length) {
    if (x.country) parts[0] = x.country;
    return [...new Set(parts.map(zhPlace))].join(' · ');
  }
  return zhPlace(x.country || '');
}

async function req(path, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), options.timeoutMs || 30000);
  let response;
  try {
    response = await fetch(path, {
    ...options,
    signal: controller.signal,
    headers: {
      'Content-Type': 'application/json',
      Authorization: 'Bearer ' + state.token,
      ...(options.headers || {}),
    },
    });
  } catch (error) {
    throw Error(error.name === 'AbortError' ? '请求超时，请检查网络后重试' : '网络连接失败，请检查网络后重试');
  } finally { clearTimeout(timer); }
  const data = await response.json().catch(() => ({}));
  if (response.status === 401) {
    sessionStorage.removeItem('exitweave-token');
    state.token = '';
    login('令牌无效或已失效');
    throw Error(data.error || '需要管理令牌');
  }
  if (!response.ok) {
    const error = Error(data.error || ('请求失败（' + response.status + '）'));
    error.status = response.status;
    throw error;
  }
  return data;
}

const post = (path, body = {}) => req(path, {
  method: 'POST',
  body: JSON.stringify(body),
});

function closeUtilityDialogs() {
  document.querySelectorAll('.utility-dialog[open]').forEach((dialog) => dialog.close());
}

function closeUtilityMenu(restoreFocus = false) {
  const button = $('utility-menu-button');
  const menu = $('utility-menu-list');
  menu.classList.add('hidden');
  button.setAttribute('aria-expanded', 'false');
  if (restoreFocus) button.focus();
}

function openUtilityDialog(id, opener) {
  closeUtilityMenu();
  closeUtilityDialogs();
  state.dialogOpener = opener || document.activeElement;
  const dialog = $(id);
  if (!dialog.open) dialog.showModal();
}

function login(message = '') {
  closeUtilityMenu();
  closeUtilityDialogs();
  $('login-error').textContent = message;
  const dialog = $('token-dialog');
  if (!dialog.open) dialog.showModal();
}

function showToast(message, bad = false) {
  const toast = $('toast');
  toast.textContent = message;
  toast.classList.toggle('bad', bad);
  toast.classList.add('visible');
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => toast.classList.remove('visible'), 5000);
}

function note(message, bad = false) {
  const element = $('notice');
  element.textContent = message;
  element.classList.toggle('bad', bad);
  element.classList.remove('hidden');
  setTimeout(() => element.classList.add('hidden'), 5000);
  if (document.querySelector('.utility-dialog[open]')) showToast(message, bad);
}

function syncActionButtons() {
  const pending = state.pendingAction;
  const activeExit = state.data?.exit;
  const refreshButton = $('refresh-button');
  refreshButton.disabled = pending?.type === 'refresh';
  refreshButton.textContent = pending?.type === 'refresh' ? '正在刷新…' : '刷新节点';

  const disconnectButton = $('disconnect-button');
  disconnectButton.disabled = !activeExit || !!state.connectionRequest
    || !!state.data?.connection_task?.running || pending?.type === 'disconnect';
  disconnectButton.textContent = pending?.type === 'disconnect' ? '正在断开…' : '断开全部出口';
}

function beginAction(type, nodeId = '') {
  if (state.pendingAction) return null;
  const action = { type, nodeId };
  state.pendingAction = action;
  syncActionButtons();
  if (type === 'connect') renderRows();
  return action;
}

function finishAction(action) {
  if (state.pendingAction !== action) return;
  state.pendingAction = null;
  syncActionButtons();
  if (action.type === 'connect') renderRows();
}

function esc(value) {
  return String(value ?? '').replace(/[&<>\"]/g, (character) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
  }[character]));
}

function slotSettings(data, slot) {
  const entry = (data?.slots || []).find((x) => x.slot === slot);
  return entry?.settings || data?.slot_settings?.[String(slot)]
    || (slot === 1 ? data?.routing : null) || {};
}
function selectSlot(slot) {
  state.selectedSlot = slot;
  sessionStorage.setItem('exitweave-selected-slot', String(slot));
  nodePage = 1;
  if (state.data) {
    $('residential-toggle').checked = !!slotSettings(state.data, slot).residential_only;
    renderSlots(state.data);
    renderExitRow(state.data);
    renderCurrent(state.data);
  }
  renderRows();
}
let nodePage = 1;
const pendingSlotSettings = new Map();
const pendingFav = new Map(); const pendingDelete = new Set();
function renderRows() {
  if (state.data) {
    const results = state.data.test_results || {};
    state.testResults = Object.fromEntries(
      Object.entries(results).map(([id, r]) => [id, !!r.available]));
    if (state.testingNodeId && !state.data.testing_node_id
        && results[state.testingNodeId]) {
      const r = results[state.testingNodeId];
      note((r.available ? '✓ ' : '✗ ') + (r.message || ''), !r.available);
    }
    if (state.data.testing_node_id) state.testingNodeId = state.data.testing_node_id;
    else if (state.testingNodeId && results[state.testingNodeId]) state.testingNodeId = null;
  }
  const query = $('search-input').value.trim().toLowerCase();
  const type = $('type-filter').value;
  const country = $('country-filter').value;
  const risk = $('risk-filter')?.value || 'all';
  const fav = state.favOnly ? 'fav' : 'all';
  const activeNodeIds = new Set((state.data?.slots || []).filter((x) => x.exit).map((x) => x.exit.node_id));
  const activeNodeId = state.data?.exit?.node_id;
  const selectedSlot = state.selectedSlot || 1;
  const slotEntry = (state.data?.slots || []).find((x) => x.slot === selectedSlot);
  const routing = slotEntry?.settings || state.data?.slot_settings?.[String(selectedSlot)]
    || (selectedSlot === 1 ? state.data?.routing : null) || {};
  const favorites = state.data?.favorite_node_ids || state.data?.routing?.favorite_node_ids || [];
  const standbyIds = state.data?.standby_by_slot?.[String(selectedSlot)]
    || slotEntry?.standby_node_ids || state.data?.standby_node_ids || [];
  const routingAllows = (node) => {
    if (routing.ip_type === 'residential' && !(node.ip_type === 'residential' || node.ip_type === 'mobile')) return false;
    if (routing.ip_type === 'hosting' && node.ip_type !== 'hosting') return false;
    if (routing.mode === 'favorites') return favorites.includes(node.id);
    if (routing.mode === 'fixed_region' && routing.force_country) return node.country_short === routing.force_country || node.country === routing.force_country;
    if (routing.mode === 'fixed_ip' && routing.fixed_node_id) return node.id === routing.fixed_node_id;
    return true;
  };
  const otherActiveIds = new Set((state.data?.slots || [])
    .filter((x) => x.exit && x.slot !== selectedSlot).map((x) => x.exit.node_id));
  const list = state.nodes.filter((node) => (
    !otherActiveIds.has(node.id)
    && routingAllows(node)
    && (!routing.residential_only || node.ip_type === 'residential')
    && (type === 'all' || node.ip_type === type)
    && (country === 'all' || node.country_short === country)
    && (risk === 'all' || (node.risk_level || 'unknown') === risk)
    && (fav === 'all' || (fav === 'fav') === favorites.includes(node.id))
    && [node.hostname, node.country, node.location, placeName(node), node.ip].join(' ').toLowerCase().includes(query)
  )).sort((left, right) => (Number(activeNodeIds.has(right.id)) - Number(activeNodeIds.has(left.id))) || (Number(standbyIds.includes(right.id)) - Number(standbyIds.includes(left.id))));
  $('list-count').textContent = '槽位 ' + selectedSlot + ' 目录 · ' + list.length + ' / ' + state.nodes.length + ' 个节点 · 预备 ' + standbyIds.length + '/' + (state.data?.standby_target || 3);
  const pageSize = 20;
  const pageCount = Math.max(1, Math.ceil(list.length / pageSize));
  if (nodePage > pageCount) nodePage = pageCount;
  const pageList = list.slice((nodePage - 1) * pageSize, nodePage * pageSize);
  const pager = $('node-pager');
  if (pager) {
    pager.innerHTML = '<button class="button secondary small" id="pager-prev" ' + (nodePage <= 1 ? 'disabled' : '') + '>上一页</button>'
      + '<span>第 ' + nodePage + ' / ' + pageCount + ' 页</span>'
      + '<button class="button secondary small" id="pager-next" ' + (nodePage >= pageCount ? 'disabled' : '') + '>下一页</button>';
    const prev = $('pager-prev'), next = $('pager-next');
    if (prev) prev.onclick = () => { nodePage -= 1; renderRows(); };
    if (next) next.onclick = () => { nodePage += 1; renderRows(); };
  }
  $('node-rows').innerHTML = pageList.length ? pageList.map((node) => (
    '<tr' + (activeNodeIds.has(node.id) ? ' class="active-node-row"' : (standbyIds.includes(node.id) ? ' class="standby-node-row"' : '')) + '><td><b>'
    + esc(placeName(node) || '未知地区') + '</b><small>' + esc(node.hostname)
    + '</small></td><td><code>' + esc(node.ip)
    + '</code></td><td><span class="type ' + esc(node.ip_type || 'unknown') + '">'
    + (labels[node.ip_type] || labels.unknown) + '<small>'
    + esc(node.ip_type_confidence || 'low') + ' 置信度</small></span> '
    + '<span class="risk ' + esc(node.risk_level || 'unknown') + '" title="'
    + esc((node.risk_reasons || []).join(', ')) + '">'
    + (riskLabels[node.risk_level] || riskLabels.unknown)
    + (node.num_vpn_sessions ? '<small>' + node.num_vpn_sessions + ' VPN会话</small>' : '')
    + '</span></td><td>'
    + (node.ping > 0 ? Math.round(node.ping) + ' ms' : '—') + '</td><td>'
    + ((node.speed || 0) >= 1e6 ? Math.round(node.speed / 1e6) + ' Mbps' : '—')
    + '</td><td><div class="node-actions">' + (standbyIds.includes(node.id) ? '<button class="button secondary small standby-badge" disabled>预备</button>' : '<span class="standby-placeholder" aria-hidden="true"></span>') + '<button class="button secondary small test-node" data-id="'
    + esc(node.id) + '" ' + (state.testingNodeId ? 'disabled' : '')
    + '>' + (state.testingNodeId === node.id ? '测试中…'
      : state.testResults?.[node.id] === true ? '✓ 可用'
      : state.testResults?.[node.id] === false ? '✗ 不可用' : '测试') + '</button> '
    + '<button class="button primary small connect" data-id="'
    + esc(node.id) + '" ' + ((activeNodeIds.has(node.id) || !state.data?.platform_supported || state.pendingAction?.type === 'connect'
      || state.connectionRequest || state.data?.connection_task?.running) ? 'disabled' : '')
    + '>' + (state.pendingAction?.type === 'connect' && state.pendingAction.nodeId === node.id
      ? '正在连接…' : activeNodeIds.has(node.id) ? '已连接' : '连接') + '</button> '
    + '<button class="button secondary small fav-node' + (favorites.includes(node.id) ? ' faved' : '') + '" data-id="' + esc(node.id) + '">' + (favorites.includes(node.id) ? '★ 收藏' : '☆ 收藏') + '</button> '
    + '<button class="button secondary small delete-node" data-id="'
    + esc(node.id) + '">删除</button></div></td></tr>'
  )).join('') : '<tr><td colspan="6" class="loading">没有符合条件的节点</td></tr>';
  document.querySelectorAll('.connect').forEach((button) => {
    button.onclick = () => connect(button.dataset.id);
  });
  document.querySelectorAll('.test-node').forEach((button) => {
    button.onclick = () => testNode(button.dataset.id);
  });
  document.querySelectorAll('.delete-node').forEach((button) => {
    button.onclick = () => deleteNode(button.dataset.id);
  });
  document.querySelectorAll('.fav-node').forEach((button) => {
    button.onclick = async () => {
      const favs = state.data.favorite_node_ids || (state.data.favorite_node_ids = []);
      if (state.data.routing) state.data.routing.favorite_node_ids = favs;
      const i = favs.indexOf(button.dataset.id);
      if (i >= 0) favs.splice(i, 1); else favs.push(button.dataset.id);
      pendingFav.set(button.dataset.id, i < 0);
      renderRows();
      await post('/api/favorite', {node_id: button.dataset.id});
      await refresh();
      pendingFav.delete(button.dataset.id);
    };
  });
}

function renderLogs(data) {
  const events = data.events || [];
  $('event-log').innerHTML = events.length ? events.map((event) => (
    '<li><time>' + esc(event.time) + '</time><span>' + esc(event.message) + '</span></li>'
  )).join('') : '<li class="log-empty">暂无事件</li>';
  const lines = data.tunnel_log || [];
  $('openvpn-log').textContent = lines.length ? lines.join('\n') : '暂无 OpenVPN 输出';
  const protocol = data.protocol_status || {};
  const protocolLines = [protocol.error, ...(protocol.log || [])].filter(Boolean);
  $('protocol-log').textContent = protocolLines.length
    ? protocolLines.join('\n') : '暂无 sing-box 输出';
  $('protocol-state').textContent = protocol.available
    ? '协议进程正在运行' : '协议服务未运行';
  $('protocol-state').className = 'pill ' + (protocol.available ? 'good' : 'muted');
  const status = data.tunnel_status || 'down';
  $('tunnel-state').textContent = status === 'up' ? '隧道已连接'
    : status === 'connecting' ? '正在握手' : '隧道未连接';
  $('tunnel-state').className = 'pill ' + (status === 'up' ? 'good'
    : status === 'connecting' ? 'working' : 'muted');
}

function renderUpdate(data) {
  const update = data || {};
  const task = update.task_status || { state: 'idle', running: false, message: '' };
  const stateElement = $('update-state');
  const messageElement = $('update-message');
  const detailElement = $('update-detail');
  const checkButton = $('update-check-button');
  const applyButton = $('update-apply-button');
  const taskRunning = !!task.running;

  let label = '尚未检查';
  let style = 'muted';
  let message = '从 GitHub 检查 ExitWeave 的最新提交。';

  if (taskRunning) {
    label = '更新中';
    style = 'working';
    message = task.message || '更新任务正在执行，请稍候。';
  } else if (task.state === 'succeeded') {
    label = '更新完成';
    style = 'good';
    message = task.message || '更新完成，ExitWeave 服务已重启。';
  } else if (task.state === 'failed') {
    label = '更新失败';
    style = 'bad';
    message = task.message || '更新任务失败，请检查 VPS 服务日志。';
  } else if (update.error) {
    label = '检查失败';
    style = 'bad';
    message = update.error;
  } else if (update.ok) {
    if (update.update_available && !update.can_update) {
      label = '暂不可更新';
      style = 'bad';
      message = update.blocked_reason || '当前环境不满足在线更新条件。';
    } else if (update.update_available) {
      label = '发现更新';
      style = 'working';
      message = '发现新的 GitHub 提交，可以更新 ExitWeave。';
    } else {
      label = '已是最新';
      style = 'good';
      message = '当前版本已经是最新版本。';
    }
  }

  stateElement.textContent = label;
  stateElement.className = 'pill ' + style;
  messageElement.textContent = message;
  const current = update.current_commit_short || '未知';
  const latest = update.latest_commit_short || '未知';
  const target = task.target_commit ? task.target_commit.slice(0, 7) : '';
  const reloadAfterUpdate = sessionStorage.getItem('exitweave-update-reload') === '1';
  detailElement.textContent = update.ok
    ? '应用版本 v' + (update.current_version || '未知') + ' · 当前提交 ' + current
      + ' · 最新提交 ' + latest
      + (update.latest_message ? ' · 提交说明 ' + update.latest_message : '')
    : target ? '目标提交 ' + target : '';
  if (task.state === 'failed') sessionStorage.removeItem('exitweave-update-reload');
  if (task.state === 'idle' && reloadAfterUpdate) {
    sessionStorage.removeItem('exitweave-update-reload');
  }
  if (task.state === 'succeeded' && reloadAfterUpdate) {
    messageElement.textContent = message + ' 页面即将重新加载。';
    sessionStorage.removeItem('exitweave-update-reload');
    setTimeout(() => window.location.reload(), 1200);
  }
  checkButton.disabled = taskRunning || state.pendingAction?.type === 'check-update';
  checkButton.textContent = state.pendingAction?.type === 'check-update' ? '正在检查…' : '检查更新';
  applyButton.disabled = taskRunning || !update.ok || !update.update_available
    || !update.can_update || !update.latest_commit
    || state.pendingAction?.type === 'apply-update';
  applyButton.textContent = taskRunning ? '更新中…'
    : state.pendingAction?.type === 'apply-update' ? '正在启动更新…' : '立即更新';
}

async function checkUpdate() {
  const action = beginAction('check-update');
  if (!action) return;
  renderUpdate(state.data?.update);
  try {
    const data = await req('/api/update/check');
    state.data = { ...(state.data || {}), update: data };
    renderUpdate(data);
    if (data.ok) note(data.update_available ? '发现新版本，请确认后更新' : '当前已经是最新版本');
  } catch (error) {
    note(error.message, true);
  } finally {
    finishAction(action);
    renderUpdate(state.data?.update);
  }
}

async function applyUpdate() {
  const update = state.data?.update;
  const commit = update?.latest_commit;
  if (!commit) {
    note('请先检查更新', true);
    return;
  }
  if (!window.confirm('更新会拉取 GitHub main 分支并重启 ExitWeave 服务。活动中的 VPN 和 SOCKS5 出口会断开，确定继续吗？')) return;
  const action = beginAction('apply-update');
  if (!action) return;
  renderUpdate(update);
  sessionStorage.setItem('exitweave-update-reload', '1');
  try {
    const result = await post('/api/update/apply', { commit });
    const task = {
      state: 'queued',
      running: true,
      message: result.message || '更新任务已启动，完成后服务会自动重启',
      target_commit: commit,
    };
    state.data.update = { ...update, task_status: task };
    renderUpdate(state.data.update);
    note(task.message);
  } catch (error) {
    if (error.status >= 400 && error.status < 500) {
      sessionStorage.removeItem('exitweave-update-reload');
      note(error.message, true);
      return;
    }
    state.data.update = {
      ...update,
      task_status: {
        state: 'queued',
        running: true,
        message: '更新请求连接中断，正在确认任务状态。',
        target_commit: commit,
      },
    };
    renderUpdate(state.data.update);
    note('更新请求连接中断，面板会继续确认更新状态。');
  } finally {
    finishAction(action);
    renderUpdate(state.data?.update);
  }
}

function proxyAddress(exit) {
  return (exit.proxy_host || '127.0.0.1') + ':' + exit.port;
}

function selectedSlotEntry(data) {
  return (data?.slots || []).find((x) => x.slot === (state.selectedSlot || 1)) || null;
}

function syncRevealButton() {
  $('reveal-button').textContent = state.shown ? '隐藏凭据' : '显示凭据';
}

// Homepage SOCKS5 row follows the selected slot (card/tab click).
function renderExitRow(data) {
  syncRevealButton();
  const slot = state.selectedSlot || 1;
  const entry = selectedSlotEntry(data);
  const exit = entry?.exit || null;
  const port = entry?.socks_port || exit?.port || '—';
  const host = exit?.proxy_host
    || (data?.proxy_settings?.remote_enabled && data.proxy_settings.public_host)
    || '127.0.0.1';
  const address = host + ':' + port;
  $('exit-heading').textContent = 'SOCKS5 连接（槽位 ' + slot + '）';
  $('empty-exit').classList.add('hidden');
  $('active-exit').classList.remove('hidden');
  $('exit-name').textContent = exit ? (placeName(exit) || exit.hostname || '已连接') : '未连接';
  $('exit-ip').textContent = exit
    ? (exit.ip || '—') + ' · ' + (labels[exit.ip_type] || labels.unknown)
    : '槽位 ' + slot + ' 未连接';
  $('proxy-address').textContent = address;
  const cred = state.shown
    ? (state.credentialData?.slots || []).find((x) => x.slot === slot) : null;
  $('proxy-url').textContent = cred
    ? 'socks5://' + encodeURIComponent(cred.username) + ':'
      + encodeURIComponent(cred.password) + '@' + address
    : 'socks5://••••••••@' + address + (exit ? '' : '（未连接）');
  $('proxy-help').textContent = exit?.remote_enabled
    ? '远程连接使用上方 VPS 地址，需要用户名和密码。SOCKS5 本身不加密认证信息，仅支持 TCP。'
    : '当前代理仅供 VPS 内部使用。需要其他设备连接时，请打开右上角“设置”中的“远程代理”。';
}

function renderCurrent(data) {
  const entry = selectedSlotEntry(data);
  const exit = entry?.exit || null;
  if (exit) {
    $('current-node').textContent = placeName(exit) || exit.hostname || '已连接';
    $('current-ip').textContent = (exit.ip || '—') + ' · ' + (labels[exit.ip_type] || labels.unknown);
    $('current-port').textContent = entry.socks_port || exit.port || '—';
  } else {
    $('current-node').textContent = '未连接';
    $('current-ip').textContent = '槽位 ' + (state.selectedSlot || 1) + ' 等待选择节点';
    $('current-port').textContent = entry?.socks_port || '—';
  }
}

function render(data) {
  if (state.pendingSlots) {
    data.enabled_slots = state.pendingSlots;
    data.slots = (data.slots || []).map((s) => ({...s, enabled: s.slot <= state.pendingSlots,
      exit: s.slot <= state.pendingSlots ? s.exit : null}));
    if (state.selectedSlot > state.pendingSlots) state.selectedSlot = state.pendingSlots;
  }
  state.data = data;
  if (pendingDelete.size) data.nodes = (data.nodes || []).filter((n) => !pendingDelete.has(n.id));
  if (pendingFav.size) {
    const favs = new Set(data.favorite_node_ids || data.routing?.favorite_node_ids || []);
    pendingFav.forEach((on, id) => { if (on) favs.add(id); else favs.delete(id); });
    data.favorite_node_ids = [...favs];
    if (data.routing) data.routing.favorite_node_ids = data.favorite_node_ids;
  }
  if (pendingSlotSettings.size) {
    data.slot_settings = data.slot_settings || {};
    pendingSlotSettings.forEach((settings, slot) => {
      data.slot_settings[String(slot)] = {...data.slot_settings[String(slot)], ...settings};
      const entry = (data.slots || []).find((x) => x.slot === slot);
      if (entry) entry.settings = {...entry.settings, ...settings};
    });
  }
  if (state.selectedSlot > (data.enabled_slots || 1)) state.selectedSlot = data.enabled_slots || 1;
  state.nodes = data.nodes || [];
  $('version').textContent = 'v' + (data.version || '');
  $('node-count').textContent = state.nodes.length;
  $('last-updated').textContent = data.last_refresh
    ? '刷新于 ' + new Date(data.last_refresh * 1000).toLocaleString() : '尚未成功刷新';
  $('source-label').textContent = data.source
    ? '来源：' + data.source + (data.source_stale ? ' · 数据可能已过期' : '') : '节点来源等待中';
  $('refresh-state').textContent = data.refreshing ? '正在刷新…' : '';
  $('residential-toggle').checked = !!slotSettings(data, state.selectedSlot).residential_only;
  $('proxy-mode').textContent = data.proxy_settings?.remote_enabled ? '允许指定来源远程连接' : '仅服务器内部可用';
  const counts = Object.fromEntries(Object.keys(labels).map((key) => [
    key, state.nodes.filter((node) => node.ip_type === key).length,
  ]));
  $('type-count').textContent = counts.residential + ' / ' + counts.mobile + ' / '
    + counts.hosting + ' / ' + counts.unknown;
  const select = $('country-filter');
  const previous = select.value;
  const countryMap = new Map();
  state.nodes.forEach((node) => {
    if (!node.country_short) return;
    const entry = countryMap.get(node.country_short)
      || { name: node.country || node.country_short, count: 0 };
    entry.count += 1;
    countryMap.set(node.country_short, entry);
  });
  const countries = [...countryMap.entries()]
    .sort((a, b) => b[1].count - a[1].count || a[1].name.localeCompare(b[1].name, 'zh-CN'));
  select.innerHTML = '<option value="all">所有国家 (' + state.nodes.length + ')</option>'
    + countries.map((country) => (
      '<option value="' + esc(country[0]) + '">' + esc(country[1].name)
      + ' (' + country[1].count + ')</option>'
    )).join('');
  if (countries.some((country) => country[0] === previous)) select.value = previous;

  const activeExit = data.exit;
  if (state.credentialData?.protocol_available
      && $('credentials-dialog').open) renderProtocolLinks(state.credentialData);
  const tunnelState = data.tunnel_status || (activeExit ? 'up' : 'down');
  const switching = data.connection_task?.running || !!state.connectionRequest;
  $('connection-pill').textContent = switching ? '出口切换中' : tunnelState === 'connecting' ? '出口重连中'
    : activeExit && tunnelState === 'up' ? '出口已连接' : '尚未连接';
  $('connection-pill').className = 'pill ' + (switching || tunnelState === 'connecting' ? 'working'
    : activeExit && tunnelState === 'up' ? 'good' : 'muted');
  renderCurrent(data);
  renderExitRow(data);
  if (!data.platform_supported) note(data.platform_reason || '当前平台不支持真实隧道', true);
  else if (data.error) note(data.error, true);
  renderSlots(data);
  renderRows();
  renderLogs(data);
  renderUpdate(data.update);
  syncActionButtons();
}

async function refresh() {
  if (!state.token) return;
  try {
    const data = await req('/api/status');
    await reconcileConnectionTask(data.connection_task);
    render(data);
  } catch (error) {
    if (state.connectionRequest || state.data?.connection_task?.running) {
      const startedAt = state.connectionRequest?.started_at || 0;
      if (startedAt && Date.now() - startedAt > 120000) {
        // Backend task is long finished but panel traffic goes through the
        // dead exit (503). Stop showing a stuck "switching" state forever.
        state.connectionRequest = null;
        sessionStorage.removeItem('exitweave-connection-request');
        if (state.pendingAction?.type === 'connect') finishAction(state.pendingAction);
        note('切换结果查询超时（面板可能正走已断开的出口）。请把面板域名加入 v2rayN 直连规则后刷新。', true);
        renderRows(); syncActionButtons();
        return;
      }
      note('出口切换期间网络暂时中断，正在等待后台任务结果。');
      return;
    }
    if (state.data?.update?.task_status?.running) {
      $('update-message').textContent = '服务正在重启，面板会自动继续检查。';
      return;
    }
    if (state.token) note(error.message, true);
  }
}

async function reconcileConnectionTask(task) {
  const pending = state.connectionRequest;
  if (task?.running) {
    if (!state.pendingAction) beginAction('connect', task.node_id);
    note(task.message || '正在切换出口');
    return;
  }
  if (!pending) {
    if (state.pendingAction?.type === 'connect') finishAction(state.pendingAction);
    return;
  }
  if (task?.id === pending.request_id) {
    state.connectionRequest = null;
    sessionStorage.removeItem('exitweave-connection-request');
    if (state.pendingAction?.type === 'connect') finishAction(state.pendingAction);
    note(task.message || '连接任务已完成', task.state !== 'succeeded');
    return;
  }
  // A successful status read proves that the panel is reachable again. Retry
  // only with the same ID so a lost response cannot start a second switch.
  if (pending.submitting) return;
  pending.submitting = true;
  try {
    const result = await post('/api/connect', { node_id: pending.node_id, slot: pending.slot, request_id: pending.request_id });
    if (result.connection_task && !result.connection_task.running && state.connectionRequest === pending) {
      await reconcileConnectionTask(result.connection_task);
    }
  } catch (error) {
    if (error.status >= 400 && error.status < 500) {
      state.connectionRequest = null;
      sessionStorage.removeItem('exitweave-connection-request');
      if (state.pendingAction?.type === 'connect') finishAction(state.pendingAction);
      note(error.message, true);
    }
  } finally {
    pending.submitting = false;
  }
}

async function connect(id) {
  if (state.connectionRequest) return;
  const action = beginAction('connect', id);
  if (!action) return;
  const slot = state.selectedSlot || 1;
  const pending = { node_id: id, slot, started_at: Date.now(), request_id: Date.now().toString(36) + '-'
    + Math.random().toString(36).slice(2) };
  state.connectionRequest = pending;
  sessionStorage.setItem('exitweave-connection-request', JSON.stringify(pending));
  pending.submitting = true;
  state.shown = false;
  state.credentialData = null;
  syncRevealButton();
  try {
    const result = await post('/api/connect', { node_id: id, slot, request_id: pending.request_id });
    if (result.connection_task && !result.connection_task.running) {
      await reconcileConnectionTask(result.connection_task);
    } else {
      note(result.connection_task?.message || '连接任务已接收，正在等待切换结果。');
    }
  } catch (error) {
    if (error.status >= 400 && error.status < 500) {
      state.connectionRequest = null;
      sessionStorage.removeItem('exitweave-connection-request');
      note(error.message, true);
    } else {
      note('连接请求的响应中断，面板会继续查询后台任务结果。');
    }
  } finally {
    pending.submitting = false;
    if (!state.connectionRequest) finishAction(action);
  }
}

$('token-form').onsubmit = async (event) => {
  event.preventDefault();
  const button = event.target.querySelector('button');
  state.token = $('token-input').value.trim();
  $('login-error').textContent = '';
  button.disabled = true; button.textContent = '正在进入…';
  try {
    await req('/api/auth', {timeoutMs: 10000});
    sessionStorage.setItem('exitweave-token', state.token);
    $('token-dialog').close();
    $('token-input').value = '';
    refresh();
  } catch (error) {
    $('login-error').textContent = error.message;
  } finally {
    button.disabled = false; button.textContent = '进入面板';
  }
};

let routingMode = 'auto'; let routingIpType = 'all';
const routingDescs = {auto:'ℹ️ 自动配置：全自动测试并选择最佳 IP。当前节点没有失效时不再更换 IP；失效时立刻自动漂移到其他最快的可用节点。',favorites:'ℹ️ 仅用收藏：只连接 ☆ 收藏的节点。所有收藏都不可用时，代理会中断，不会回退到未收藏节点。',fixed_region:'ℹ️ 固定地区：只连接所选国家的节点，失效时只在该国内切换。该国节点均不可用时，代理会中断。',fixed_ip:'ℹ️ 固定 IP：锁定当前节点，不自动切换。节点失效时会尝试重连同一节点，适合需要固定出口 IP 的场景。'};
function renderRouting() {
  document.querySelectorAll('#routing-cards button').forEach((b) => b.classList.toggle('active', b.dataset.mode === routingMode));
  $('routing-country-group').classList.toggle('hidden', routingMode !== 'fixed_region');
  $('routing-desc').textContent = routingDescs[routingMode] || '';
  document.querySelectorAll('#routing-ip-cards button').forEach((b) => b.classList.toggle('active', b.dataset.ip === routingIpType));
}
document.querySelectorAll('#routing-cards button').forEach((b) => { b.onclick = () => { routingMode = b.dataset.mode; renderRouting(); }; });
document.querySelectorAll('#routing-ip-cards button').forEach((b) => { b.onclick = () => { routingIpType = b.dataset.ip; renderRouting(); }; });
let routingSlot = 1;
function loadRoutingSlot(slot) {
  routingSlot = slot;
  const r = slotSettings(state.data, slot);
  routingMode = r.mode || 'auto'; routingIpType = r.ip_type || 'all';
  $('routing-residential').checked = !!r.residential_only;
  const entry = (state.data?.slots || []).find((x) => x.slot === slot);
  $('routing-current').textContent = entry?.exit
    ? ('槽位 ' + slot + ' 当前出口：' + (placeName(entry.exit) || '') + ' ' + (entry.exit.ip || ''))
    : '槽位 ' + slot + ' 当前出口：未连接';
  const counts = state.data?.country_counts || {};
  $('routing-country').innerHTML = Object.entries(counts).sort((a,b)=>b[1].count-a[1].count).map(([code,v]) => '<option value="' + code + '">' + v.country + ' (' + v.count + ')</option>').join('');
  if (r.force_country) $('routing-country').value = r.force_country;
  renderRouting();
}
$('routing-slot').onchange = (event) => loadRoutingSlot(Number(event.target.value));
$('open-routing-button').onclick = () => {
  closeUtilityMenu();
  const enabled = state.data?.enabled_slots || 1;
  $('routing-slot').innerHTML = Array.from({length: enabled}, (_, i) =>
    '<option value="' + (i + 1) + '">槽位 ' + (i + 1) + '</option>').join('');
  $('routing-slot').value = String(state.selectedSlot || 1);
  loadRoutingSlot(state.selectedSlot || 1);
  $('routing-dialog').showModal();
};
$('routing-save').onclick = async () => {
  const slot = routingSlot;
  const entry = (state.data?.slots || []).find((x) => x.slot === slot);
  const payload = {slot, mode: routingMode, force_country: $('routing-country').value,
    ip_type: routingIpType, residential_only: $('routing-residential').checked};
  const optimistic = {...payload,
    fixed_node_id: routingMode === 'fixed_ip'
      ? (entry?.exit?.node_id || slotSettings(state.data, slot).fixed_node_id || '')
      : slotSettings(state.data, slot).fixed_node_id};
  pendingSlotSettings.set(slot, optimistic);
  if (state.data) {
    state.data.slot_settings = state.data.slot_settings || {};
    state.data.slot_settings[String(slot)] = {...slotSettings(state.data, slot), ...optimistic};
    if (entry) entry.settings = {...entry.settings, ...optimistic};
    if (slot === 1 && state.data.routing) state.data.routing = {...state.data.routing, ...optimistic};
  }
  nodePage = 1;
  $('routing-dialog').close(); note('槽位 ' + slot + ' 代理设置已保存');
  if (slot === state.selectedSlot) {
    $('residential-toggle').checked = payload.residential_only;
    renderRows();
  }
  try { await post('/api/routing', payload); await refresh(); }
  catch (e) { note('保存失败：' + e.message, true); await refresh(); }
  finally { pendingSlotSettings.delete(slot); }
};
$('add-node-button').onclick = () => $('add-node-dialog').showModal();
$('add-node-save').onclick = addNode;
$('refresh-button').onclick = async () => {
  const action = beginAction('refresh');
  if (!action) return;
  try {
    note('正在刷新节点…');
    await post('/api/refresh');
    await refresh();
    note('节点刷新完成');
  } catch (error) {
    note(error.message, true);
  } finally {
    finishAction(action);
  }
};

$('disconnect-button').onclick = async () => {
  const action = beginAction('disconnect');
  if (!action) return;
  try {
    if (state.data) { state.data.exit = null; state.data.connected_slots = 0;
      (state.data.slots || []).forEach((x) => { x.exit = null; }); renderSlots(state.data); renderExitRow(state.data); }
    renderRows(); note('全部出口已断开');
    await post('/api/disconnect');
    refresh();
  } catch (error) {
    note(error.message, true);
  } finally {
    finishAction(action);
  }
};

$('residential-toggle').onchange = async (event) => {
  const slot = state.selectedSlot || 1;
  const checked = event.target.checked;
  pendingSlotSettings.set(slot, {residential_only: checked});
  if (state.data) {
    state.data.slot_settings = state.data.slot_settings || {};
    state.data.slot_settings[String(slot)] = {...slotSettings(state.data, slot), residential_only: checked};
    const entry = (state.data.slots || []).find((x) => x.slot === slot);
    if (entry) entry.settings = {...entry.settings, residential_only: checked};
  }
  nodePage = 1; renderRows();
  try {
    await post('/api/settings', { residential_only: checked, slot });
    await refresh();
  } catch (error) {
    note(error.message, true); await refresh();
  } finally { pendingSlotSettings.delete(slot); }
};

['search-input', 'type-filter', 'country-filter', 'risk-filter'].forEach((id) => {
  $(id).addEventListener(id === 'search-input' ? 'input' : 'change', () => { nodePage = 1; renderRows(); });
});
$('fav-filter').onclick = () => {
  state.favOnly = !state.favOnly;
  $('fav-filter').textContent = state.favOnly ? '★ 已收藏' : '☆ 已收藏';
  $('fav-filter').classList.toggle('faved', !!state.favOnly);
  nodePage = 1; renderRows();
};

// SOCKS5 row button: only toggles the address credentials, no dialog.
// Slot switches keep state.shown; renderExitRow re-masks/reveals per slot.
async function toggleCredentials() {
  if (state.shown) {
    state.shown = false;
    syncRevealButton();
    if (state.data) renderExitRow(state.data);
    return;
  }
  state.shown = true;
  syncRevealButton();
  if (state.data) renderExitRow(state.data);
  if (state.credentialData) return;
  try {
    state.credentialData = await post('/api/credentials');
    if (state.shown && state.data) renderExitRow(state.data);
  } catch (error) {
    state.shown = false;
    syncRevealButton();
    if (state.data) renderExitRow(state.data);
    note(error.message, true);
  }
}

async function openCredentials(event) {
  // Open instantly; cached credentials render now, fresh ones replace them.
  openUtilityDialog('credentials-dialog', event.currentTarget);
  if (state.credentialData) renderProtocolLinks(state.credentialData);
  else $('protocol-links').innerHTML = '<p class="quiet">正在读取凭据…</p>';
  try {
    const credentials = await post('/api/credentials');
    state.credentialData = credentials;
    if (state.shown && state.data) renderExitRow(state.data);
    renderProtocolLinks(credentials);
  } catch (error) {
    $('protocol-links').innerHTML = '<p class="quiet">' + esc(error.message) + '</p>';
    note(error.message, true);
  }
}
$('reveal-button').onclick = toggleCredentials;
$('subscription-button').onclick = openCredentials;

$('credentials-dialog').addEventListener('click', (event) => {
  const dialog = $('credentials-dialog');
  if (event.target !== dialog) return;
  const rect = dialog.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right
      || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
});

function renderProtocolLinks(credentials) {
  const container = $('protocol-links');
  if (!credentials.protocol_available || !credentials.slots?.length) {
    container.innerHTML = '<p class="quiet">' + esc(credentials.protocol_error || '加密协议暂不可用') + '</p>';
    return;
  }
  const names = { vless: 'VLESS', vmess: 'VMess', trojan: 'Trojan', socks5: 'SOCKS5' };
  const clients = credentials.subscription_clients
    || { v2ray: credentials.subscription_urls || { vless: credentials.subscription_url || '' } };
  const clientLabels = {
    v2ray: 'v2rayN / v2rayNG / Shadowrocket', clash: 'Clash / Mihomo',
    'sing-box': 'sing-box', surge: 'Surge',
  };
  const subGroups = Object.entries(clientLabels)
    .filter(([client]) => clients[client])
    .map(([client, label]) => {
      const rows = Object.entries(names).map(([kind, kindLabel]) => (
        '<div class="protocol-link-row"><span>' + kindLabel + '</span><code>'
        + esc(clients[client][kind] || '') + '</code><button class="button secondary subscription-copy" data-client="'
        + client + '" data-kind="' + kind + '">复制</button></div>')).join('');
      return '<div class="protocol-slot"><h4>' + label + ' 订阅</h4>' + rows + '</div>';
    }).join('');
  const groups = credentials.slots.map((entry) => {
    const rows = Object.entries(entry.links || {}).map(([kind, link]) => (
      '<div class="protocol-link-row"><span>' + esc(names[kind] || kind) + '</span><code>'
      + esc(link) + '</code><button class="button secondary protocol-copy" data-slot="' + entry.slot
      + '" data-kind="' + esc(kind) + '">复制</button></div>'
    )).join('');
    return '<div class="protocol-slot"><h4>槽位 ' + entry.slot + ' · ' + esc(entry.label || '')
      + ' · SOCKS5 ' + entry.port + '</h4>' + rows + '</div>';
  }).join('');
  container.innerHTML = subGroups
    + '<p class="quiet">每条订阅链接只含一种协议，包含各已连接槽位的出口节点，名称为国家 IP-协议。按你用的客户端选对应分组。</p>'
    + '<h3>协议链接（按槽位）</h3>' + groups;
  container.querySelectorAll('.protocol-copy').forEach((button) => {
    button.onclick = () => {
      const entry = credentials.slots.find((x) => x.slot === Number(button.dataset.slot));
      copyText(entry?.links?.[button.dataset.kind], '协议链接已复制');
    };
  });
  container.querySelectorAll('.subscription-copy').forEach((button) => {
    button.onclick = () => copyText(
      clients[button.dataset.client]?.[button.dataset.kind], '订阅链接已复制');
  });
}

async function testNode(nodeId) {
  state.testingNodeId = nodeId;
  renderRows();
  try {
    await post('/api/test-node', { node_id: nodeId });
    note('正在测试节点可用性，约 12 秒出结果');
  } catch (error) {
    state.testingNodeId = null;
    note('测试失败：' + error.message, true);
    renderRows();
  }
}

async function addNode() {
  const payload = {name: $('add-node-name').value, country: $('add-node-country').value, config: $('add-node-config').value};
  $('add-node-dialog').close(); $('add-node-config').value = ''; note('正在添加节点…');
  try {
    await post('/api/add-node', payload);
    note('节点已添加');
    refresh();
  } catch (error) {
    note('添加失败：' + error.message, true);
  }
}

async function deleteNode(nodeId) {
  pendingDelete.add(nodeId);
  state.nodes = state.nodes.filter((n) => n.id !== nodeId);
  renderRows();
  try {
    await post('/api/delete-node', { node_id: nodeId });
    note('节点已删除');
    await refresh();
    pendingDelete.delete(nodeId);
  } catch (error) {
    note('删除失败：' + error.message, true);
  }
}

async function copyText(value, success) {
  try {
    try {
      await navigator.clipboard.writeText(value);
    } catch {
      // Panel is served over plain HTTP, where the async clipboard API
      // is unavailable outside localhost; fall back to execCommand.
      const fallback = document.createElement('textarea');
      fallback.value = value;
      fallback.setAttribute('readonly', '');
      fallback.style.position = 'fixed';
      fallback.style.left = '-9999px';
      document.body.appendChild(fallback);
      fallback.select();
      const copied = document.execCommand('copy');
      fallback.remove();
      if (!copied) throw Error('clipboard copy unavailable');
    }
    note(success);
  } catch {
    note('复制失败，请手动选择链接', true);
  }
}

$('copy-button').onclick = async () => {
  const slot = state.selectedSlot || 1;
  if (!state.shown
      || !(state.credentialData?.slots || []).some((x) => x.slot === slot)) {
    note(selectedSlotEntry(state.data)?.exit
      ? '请先显示凭据再复制' : '槽位 ' + slot + ' 未连接，没有可复制的地址', true);
    return;
  }
  try {
    const address = $('proxy-url').textContent;
    try {
      await navigator.clipboard.writeText(address);
    } catch {
      const fallback = document.createElement('textarea');
      fallback.value = address;
      fallback.setAttribute('readonly', '');
      fallback.style.position = 'fixed';
      fallback.style.left = '-9999px';
      document.body.appendChild(fallback);
      fallback.select();
      const copied = document.execCommand('copy');
      fallback.remove();
      if (!copied) throw Error('clipboard copy unavailable');
    }
    note('SOCKS5 地址已复制到剪贴板');
  } catch {
    note('复制失败，请手动选择地址', true);
  }
};

$('update-check-button').onclick = checkUpdate;
$('update-apply-button').onclick = applyUpdate;

$('utility-menu-button').onclick = (event) => {
  event.stopPropagation();
  const button = $('utility-menu-button');
  const menu = $('utility-menu-list');
  const isOpen = !menu.classList.contains('hidden');
  if (isOpen) closeUtilityMenu(true);
  else {
    menu.classList.remove('hidden');
    button.setAttribute('aria-expanded', 'true');
    menu.querySelector('[role="menuitem"]').focus();
  }
};

$('open-logs-button').onclick = (event) => openUtilityDialog('logs-dialog', event.currentTarget);
$('open-update-button').onclick = (event) => openUtilityDialog('update-dialog', event.currentTarget);
$('open-proxy-button').onclick = (event) => {
  const settings = state.data?.proxy_settings || {};
  $('proxy-remote-enabled').checked = !!settings.remote_enabled;
  $('proxy-restrict-sources').checked = !!settings.restrict_sources;
  $('protocol-domain').value = state.data?.protocol_settings?.domain || '';
  const protocolStatus = state.data?.protocol_status || {};
  $('protocol-settings-status').textContent = protocolStatus.available
    ? '协议服务正在运行' : protocolStatus.error || '填入域名并申请 HTTPS 证书后启用。';
  const pageHost = window.location.hostname;
  $('proxy-public-host').value = settings.public_host
    || (pageHost === 'localhost' || pageHost === '127.0.0.1' || pageHost.includes(':') ? '' : pageHost);
  $('proxy-allowed-sources').value = (settings.allowed_sources || []).join('\n');
  $('proxy-settings-error').textContent = '';
  $('proxy-client-ip').textContent = state.data?.client_ip || '未知';
  openUtilityDialog('proxy-dialog', event.currentTarget);
};
$('proxy-use-client-ip').onclick = () => {
  const address = state.data?.client_ip;
  if (!address || address.includes(':') || address.startsWith('127.')) {
    $('proxy-settings-error').textContent = '无法获取可用的公网 IPv4，请手动填写连接设备的公网 IPv4。';
    return;
  }
  $('proxy-allowed-sources').value = address + '/32';
  $('proxy-settings-error').textContent = '';
};
$('proxy-settings-form').onsubmit = async (event) => {
  event.preventDefault();
  const action = beginAction('proxy-settings');
  if (!action) return;
  const button = $('proxy-save-button');
  button.disabled = true;
  button.textContent = '正在保存…';
  $('proxy-settings-error').textContent = '';
  const proxyPayload = {
      remote_enabled: $('proxy-remote-enabled').checked,
      public_host: $('proxy-public-host').value.trim(),
      allowed_sources: $('proxy-allowed-sources').value.trim(),
      restrict_sources: $('proxy-restrict-sources').checked,
    };
  $('proxy-dialog').close(); note('代理设置已保存，当前出口已断开。请重新选择节点连接。');
  try {
    await post('/api/proxy/settings', proxyPayload);
    state.shown = false;
    state.credentialData = null;
    syncRevealButton();
    if (state.data) renderExitRow(state.data);
    refresh();
  } catch (error) {
    $('proxy-settings-error').textContent = error.message;
  } finally {
    button.disabled = false;
    button.textContent = '保存设置';
    finishAction(action);
  }
};
$('protocol-domain-save').onclick = async () => {
  const button = $('protocol-domain-save');
  button.disabled = true;
  $('protocol-settings-status').textContent = '域名已保存。确认 DNS 的 A 记录已经指向 VPS，再申请证书。';
  try {
    await post('/api/protocol/settings', { domain: $('protocol-domain').value.trim() });
    refresh();
  } catch (error) {
    $('protocol-settings-status').textContent = error.message;
  } finally {
    button.disabled = false;
  }
};
$('protocol-certificate-button').onclick = async () => {
  const button = $('protocol-certificate-button');
  button.disabled = true;
  button.textContent = '正在申请…';
  try {
    await post('/api/protocol/certificate');
    await refresh();
    $('protocol-settings-status').textContent = '证书已申请。连接 VPN 节点后即可使用协议和订阅。';
  } catch (error) {
    $('protocol-settings-status').textContent = error.message;
  } finally {
    button.disabled = false;
    button.textContent = '申请 HTTPS 证书';
  }
};
document.querySelectorAll('[data-close-dialog]').forEach((button) => {
  button.onclick = () => $(button.dataset.closeDialog).close();
});
document.querySelectorAll('.utility-dialog').forEach((dialog) => {
  dialog.addEventListener('close', () => {
    const opener = state.dialogOpener;
    state.dialogOpener = null;
    if (opener && document.contains(opener)) opener.focus();
  });
});
document.addEventListener('click', (event) => {
  if (!event.target.closest('.utility-menu')) closeUtilityMenu();
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !$('utility-menu-list').classList.contains('hidden')) {
    closeUtilityMenu(true);
  }
});

if (state.token) refresh();
else login();
setInterval(refresh, 1000);

function renderSlots(data) {
  const slots = (data.slots || []).filter((s) => s.enabled);
  const enabled = data.enabled_slots || 1;
  const max = data.max_slots || 10;
  $('slots-summary').textContent = '已连接 ' + (data.connected_slots || 0) + ' / 启用 ' + enabled + ' / 共 ' + max;
  const select = $('enabled-slots');
  if (select.options.length !== max) {
    select.innerHTML = Array.from({length: max}, (_, i) =>
      '<option value="' + (i + 1) + '">' + (i + 1) + ' 个</option>').join('');
  }
  if (!state.pendingSlots) select.value = String(enabled);
  const connectSelect = $('connect-slot');
  connectSelect.innerHTML = slots.map((s) =>
    '<option value="' + s.slot + '">槽位 ' + s.slot + (s.exit ? '（已连接，切换）' : '（空）') + '</option>').join('');
  connectSelect.value = String(state.selectedSlot || 1);
  const tabs = $('slot-tabs');
  if (tabs) {
    tabs.innerHTML = slots.map((s) => '<button type="button" role="tab" class="slot-tab'
      + (s.slot === state.selectedSlot ? ' active' : '') + '" data-slot="' + s.slot
      + '" aria-selected="' + (s.slot === state.selectedSlot) + '">槽位 ' + s.slot
      + '<small>' + esc(s.exit ? ((placeName(s.exit) || '') + ' ' + (s.exit.ip || '')) : '空') + '</small></button>').join('');
    tabs.querySelectorAll('.slot-tab').forEach((button) => {
      button.onclick = () => selectSlot(Number(button.dataset.slot));
    });
  }
  $('slot-cards').innerHTML = slots.map((s) => {
    const exit = s.exit;
    return '<div class="slot-card' + (exit ? ' connected' : '') + (s.slot === state.selectedSlot ? ' selected' : '') + '" data-slot="' + s.slot + '" role="button" tabindex="0" aria-pressed="' + (s.slot === state.selectedSlot) + '"><span class="label">槽位 ' + s.slot
      + ' · SOCKS5 ' + s.socks_port + '</span><b>' + esc(exit ? (placeName(exit) || exit.hostname || '已连接') : '未连接') + '</b>'
      + '<small>' + esc(exit ? ((exit.hostname || '') + ' ' + (exit.ip || '')) : '从节点列表连接，或选槽位后连接') + '</small>'
      + '<small>状态：' + esc(exit ? s.status : '空闲') + ' · 预备 ' + (s.standby_node_ids || []).length + '/3</small>'
      + '<small>设置：' + esc(({auto:'自动',favorites:'仅收藏',fixed_ip:'固定IP',fixed_region:'固定地区'})[s.settings?.mode] || '自动')
      + (s.settings?.force_country ? ' ' + esc(s.settings.force_country) : '')
      + ' · ' + esc(({all:'所有IP',residential:'住宅IP',hosting:'机房IP'})[s.settings?.ip_type] || '所有IP')
      + (s.settings?.residential_only ? ' · 仅家宽' : '') + '</small>'
      + (exit ? '<button class="button danger small slot-disconnect" data-slot="' + s.slot + '">断开槽位 ' + s.slot + '</button>' : '')
      + '</div>';
  }).join('');
  document.querySelectorAll('.slot-disconnect').forEach((button) => {
    button.onclick = (event) => {
      event.stopPropagation();
      disconnectSlot(Number(button.dataset.slot));
    };
  });
  document.querySelectorAll('.slot-card').forEach((card) => {
    card.onclick = () => selectSlot(Number(card.dataset.slot));
    card.onkeydown = (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        selectSlot(Number(card.dataset.slot));
      }
    };
  });
}

async function disconnectSlot(slot) {
  if (state.data?.slots) {
    const entry = state.data.slots.find((s) => s.slot === slot);
    if (entry) { entry.exit = null; entry.status = 'down'; }
    state.data.connected_slots = state.data.slots.filter((s) => s.exit).length;
    if (!state.data.connected_slots) state.data.exit = null;
    renderSlots(state.data); renderExitRow(state.data); renderCurrent(state.data); renderRows(); note('槽位 ' + slot + ' 已断开');
  }
  try { await post('/api/disconnect', {slot}); refresh(); }
  catch (error) { note(error.message, true); refresh(); }
}

$('connect-slot').onchange = (event) => selectSlot(Number(event.target.value));
$('enabled-slots').onchange = async (event) => {
  const count = Number(event.target.value);
  state.pendingSlots = count;
  if (state.data) {
    state.data.enabled_slots = count;
    state.data.slots = (state.data.slots || []).map((s) => ({...s, enabled: s.slot <= count, exit: s.slot <= count ? s.exit : null}));
    renderSlots(state.data);
  }
  note('启用槽位数已设为 ' + count);
  try {
    await post('/api/slots', {enabled_slots: count});
    if (state.pendingSlots === count) state.pendingSlots = null;
  } catch (error) {
    if (state.pendingSlots === count) state.pendingSlots = null;
    note('保存失败：' + error.message, true);
  }
  refresh();
};
