// The paid plans of the landing page: loaded only when something is for sale (see the end of index.html).
import { CHECKOUT } from "./account.js?b=20261223a";
const PLANS = `
      <h2 data-i18n="price.title"></h2>
      <p class="sub" data-i18n="price.sub"></p>
      <div class="plans three">
        <div class="plan">
          <h3 data-i18n="price.free"></h3>
          <div class="price">$0</div>
          <p class="note" data-i18n="price.freeNote"></p>
          <ul><li data-i18n="price.f1"></li><li data-i18n="price.f2"></li><li data-i18n="price.f3"></li><li data-i18n="price.f4"></li></ul>
          <a class="btn primary" href="app.html" data-i18n="price.freeCta"></a>
        </div>
        <div class="plan dark">
          <h3><span data-i18n="price.pass"></span><span class="badge" data-soon data-i18n="price.proBadge"></span></h3>
          <div class="price"><span data-i18n="price.passPrice"></span></div>
          <div class="price-sub"><s data-i18n="price.passWas"></s> <span data-i18n="price.once"></span></div>
          <p class="note" data-i18n="price.passNote"></p>
          <ul><li data-i18n="price.s1"></li><li data-i18n="price.p5"></li><li data-i18n="price.p6"></li><li data-i18n="price.s2"></li><li data-i18n="price.p1"></li><li data-i18n="price.p3"></li></ul>
          <a class="btn signal" data-buy="pass" href="https://github.com/cesaralves2019/telpe-site/issues/1" target="_blank" rel="noopener" data-i18n="price.proCta"></a>
          <p class="note" data-soon style="margin:10px 0 0" data-i18n="price.proHow"></p>
        </div>
        <div class="plan">
          <h3><span data-i18n="price.pro"></span><span class="badge" data-soon data-i18n="price.proBadge"></span></h3>
          <div class="price"><span data-i18n="price.proPrice"></span><small data-i18n="price.per"></small></div>
          <p class="note" data-i18n="price.proNote"></p>
          <ul><li data-i18n="price.r1"></li><li data-i18n="price.s2"></li><li data-i18n="price.p7"></li><li data-i18n="price.p2"></li><li data-i18n="price.p4"></li></ul>
          <a class="btn primary" data-buy="pro_month" href="https://github.com/cesaralves2019/telpe-site/issues/1" target="_blank" rel="noopener" data-i18n="price.proCta"></a>
          <p class="note" style="margin:10px 0 0" hidden><a data-buy="pro_year" href="#" data-i18n="price.buyYear"></a></p>
        </div>
      </div>
`;
export function show(box) {
  box.innerHTML = PLANS;
  const links = [...box.querySelectorAll("[data-buy]")].filter((a) => CHECKOUT[a.dataset.buy]);
  if (links.length) box.querySelectorAll("[data-soon]").forEach((el) => el.remove());
  const keys = { pass: "price.buyPass", pro_month: "price.buyPro", pro_year: "price.buyYear" };
  for (const a of links) {
    a.href = CHECKOUT[a.dataset.buy]; a.removeAttribute("target");
    a.dataset.i18n = keys[a.dataset.buy];
    if (a.parentElement.hidden) a.parentElement.hidden = false;
  }
  window.SP.apply(box);
}
