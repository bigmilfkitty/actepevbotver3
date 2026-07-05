const BOT_URL = "https://actepevbot-production.up.railway.app/lead";
const SECRET = "Ogxmwa";
const PAGE_DIRECTION = "Главная";

function sendLeadToBot(data) {
  fetch(BOT_URL, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Secret": SECRET
    },
    body: JSON.stringify(data),
  }).then(r => r.json()).then(r => console.log("Ответ:", r)).catch(e => console.error("Ошибка:", e));
}

// Перехватываем fetch запросы
const originalFetch = window.fetch;
window.fetch = function(url, options) {
  if (url && url.toString().includes("admin-post")) {
    try {
      const body = options && options.body ? options.body : "";
      const params = new URLSearchParams(body);
      
      if (params.get("action") === "ussuri_request_submit") {
        console.log("Перехвачен запрос формы!");
        
        const times = params.getAll("callback_time[]");
        
        sendLeadToBot({
          name:          params.get("name") || "",
          phone:         params.get("phone") || "",
          service:       params.get("service") || "",
          callback_time: times.join(', '),
          direction:     params.get("source") || PAGE_DIRECTION,
          url:           window.location.href,
        });
      }
    } catch(e) {
      console.error("Ошибка перехвата:", e);
    }
  }
  return originalFetch.apply(this, arguments);
};
