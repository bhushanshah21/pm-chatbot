// The only script on the page: while a question is being answered, say so
// and stop a second click from sending it twice. The page works without it.
document.addEventListener("DOMContentLoaded", function () {
  var form = document.getElementById("ask");
  if (!form) return;
  var box = document.getElementById("q");
  var busy = false;
  function working(e) {
    if (busy) { e.preventDefault(); return; }
    busy = true;
    var shown = document.getElementById("working");
    if (shown) shown.hidden = false;
  }
  form.addEventListener("submit", function (e) {
    working(e);
    var button = form.querySelector("button[type=submit]");
    if (button) button.disabled = true;
  });
  // The sample questions: a button's own value is the question, so it isn't disabled before the form sends it.
  var suggest = document.getElementById("suggest");
  if (suggest) suggest.addEventListener("submit", working);
  if (box) {
    box.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey && box.value.trim()) {
        e.preventDefault();
        form.requestSubmit ? form.requestSubmit() : form.submit();
      }
    });
    if (!box.disabled) box.focus();
  }
  var last = document.querySelector(".turns > li:last-child");
  if (last) last.scrollIntoView({ block: "start" });
});
