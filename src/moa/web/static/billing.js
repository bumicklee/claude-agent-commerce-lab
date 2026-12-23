// 정기 구매용 결제 수단 등록. 포트원이 내준 빌링키만 서버로 보낸다. 카드 번호는 우리 서버에 오지 않는다.
(function () {
  var box = document.getElementById("portone-billing");
  var button = document.getElementById("portone-issue");
  var form = document.getElementById("billing-form");
  var note = document.getElementById("portone-note");
  if (!box || !button || !form) return;
  var request = JSON.parse(box.textContent);
  button.addEventListener("click", function () {
    if (!window.PortOne) { if (note) note.textContent = "결제창을 불러오지 못했습니다."; return; }
    window.PortOne.requestIssueBillingKey(request).then(function (response) {
      if (!response || response.code !== undefined || !response.billingKey) { if (note) note.textContent = "카드 등록이 끝나지 않았습니다."; return; }
      form.elements["billing_key"].value = response.billingKey;
      form.submit();
    });
  });
})();
