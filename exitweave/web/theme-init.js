// 首帧前同步恢复深浅色：必须在样式表之前以普通（非 defer/async）脚本加载。
// 注意不能写成 index.html 内联脚本——服务端 CSP 是 script-src 'self'，
// 内联脚本会被浏览器拦截，刷新就会直接跳回深色默认。
(() => {
  let theme = 'dark';
  try {
    const saved = localStorage.getItem('exitweave-theme');
    if (saved === 'light' || saved === 'dark') theme = saved;
  } catch (e) { /* localStorage 不可用时用深色默认 */ }
  const root = document.documentElement;
  root.dataset.theme = theme;
  root.style.colorScheme = theme;
  root.style.backgroundColor = theme === 'light' ? '#f6f0e2' : '#060b18';
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = theme === 'light' ? '#f6f0e2' : '#101820';
})();
