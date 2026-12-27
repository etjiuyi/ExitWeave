// 首帧前同步决定深浅色：必须在样式表之前以普通（非 defer/async）脚本加载。
// 注意不能写成 index.html 内联脚本——服务端 CSP 是 script-src 'self'，
// 内联脚本会被浏览器拦截，刷新就会直接跳回深色默认。
// 规则：手动选过（localStorage 有记录）就记住选择；首次进入（无记录）
// 跟随本机系统设置 prefers-color-scheme，系统切换时也实时跟随，
// 直到用户手动点切换按钮为止。
(() => {
  const savedTheme = () => {
    try {
      const saved = localStorage.getItem('exitweave-theme');
      return (saved === 'light' || saved === 'dark') ? saved : null;
    } catch (e) { return null; }
  };
  const systemTheme = () => {
    try {
      return window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
    } catch (e) { return 'dark'; }
  };
  const apply = (theme) => {
    const root = document.documentElement;
    root.dataset.theme = theme;
    root.style.colorScheme = theme;
    root.style.backgroundColor = theme === 'light' ? '#f6f0e2' : '#060b18';
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === 'light' ? '#f6f0e2' : '#101820';
  };
  apply(savedTheme() || systemTheme());
  // 未手动选择时实时跟随系统深浅切换；一旦手动选过（有记录）不再跟随。
  try {
    const media = window.matchMedia('(prefers-color-scheme: light)');
    const onChange = () => { if (!savedTheme()) apply(systemTheme()); };
    if (media.addEventListener) media.addEventListener('change', onChange);
    else if (media.addListener) media.addListener(onChange);
  } catch (e) { /* 不支持 matchMedia 时保持首帧主题 */ }
})();
