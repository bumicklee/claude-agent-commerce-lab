// 포트원 결제창 열기. 값은 서버가 만든 것만 쓴다(금액을 브라우저에서 정하지 않는다).
// 결제창이 준 결과는 믿지 않는다. 끝나면 서버로 돌아가고, 서버가 결제사에 다시 묻는다.
(function () {
  var box = document.getElementById("portone-request");
  var button = document.getElementById("portone-pay");
  var note = document.getElementById("portone-note");
  if (!box || !button) return;
  var request = JSON.parse(box.textContent);
  var returnUrl = box.getAttribute("data-return");
  function say(text) { if (note) note.textContent = text; }
  button.addEventListener("click", function () {
    if (!window.PortOne) { say("결제창을 불러오지 못했습니다. 잠시 뒤에 다시 해 주세요."); return; }
    button.disabled = true;
    request.redirectUrl = returnUrl;
    window.PortOne.requestPayment(request).then(function (response) {
      if (response && response.code !== undefined) { say("결제가 끝나지 않았습니다: " + (response.message || response.code)); button.disabled = false; return; }
      window.location.href = returnUrl;
    }).catch(function () { say("결제창에서 오류가 났습니다."); button.disabled = false; });
  });
})();
