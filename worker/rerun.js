// 小誠誠短線選股模型：一鍵重跑（Cloudflare Worker）
// 需要在 Worker 設定一個 Secret：GH_TOKEN（GitHub 細權限 token，只開 sus-stock-picker 的 Actions 讀寫）
const REPO = "a0983488865-sys/sus-stock-picker";
const ALLOW = "https://a0983488865-sys.github.io";

export default {
  async fetch(req, env) {
    const cors = { "Access-Control-Allow-Origin": ALLOW, "Access-Control-Allow-Methods": "POST, OPTIONS", "Content-Type": "application/json; charset=utf-8" };
    if (req.method === "OPTIONS") return new Response(null, { headers: cors });
    const out = (msg, ok) => new Response(JSON.stringify({ ok, msg }), { headers: cors });
    if (req.method !== "POST") return out("請從選股網頁按「重跑清單」。", false);
    if (!env.GH_TOKEN) return out("Worker 還沒設定 GH_TOKEN。", false);
    const gh = (path, opt = {}) => fetch("https://api.github.com/repos/" + REPO + path, {
      ...opt, headers: { "Authorization": "Bearer " + env.GH_TOKEN, "Accept": "application/vnd.github+json", "User-Agent": "sus-rerun", ...(opt.headers || {}) } });
    // 台灣時間
    const tw = new Date(Date.now() + 8 * 3600 * 1000);
    const dow = tw.getUTCDay(), hm = tw.getUTCHours() * 100 + tw.getUTCMinutes();
    const weekday = dow >= 1 && dow <= 5;
    let wf, name;
    if (weekday && hm >= 900 && hm < 1325) { wf = "intraday.yml"; name = "盤中尾盤版"; }
    else if (weekday && hm >= 1325 && hm < 1335) return out("現在 13:25~13:35 正在收盤，資料還沒定，請 13:35 以後再按。", false);
    else { wf = "daily.yml"; name = "每日清單"; }
    // 10 分鐘冷卻
    const r = await gh("/actions/workflows/" + wf + "/runs?per_page=5");
    if (!r.ok) return out("GitHub 回應錯誤（" + r.status + "），請稍後再試。", false);
    const runs = (await r.json()).workflow_runs || [];
    const since = Date.now() - 10 * 60 * 1000;
    if (runs.some(x => x.status !== "completed" || Date.parse(x.created_at) > since))
      return out("「" + name + "」10 分鐘內已經跑過或正在跑，不用重按，網頁會自己更新。", true);
    const d = await gh("/actions/workflows/" + wf + "/dispatches", { method: "POST", body: JSON.stringify({ ref: "main" }) });
    if (d.status !== 204) return out("觸發失敗（" + d.status + "），請稍後再試。", false);
    return out("已開始重跑「" + name + "」，約 6 分鐘後網頁會自己更新。", true);
  }
};
