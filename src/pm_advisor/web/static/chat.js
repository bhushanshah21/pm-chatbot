// The only script on the page: while a question is being answered, say so
// and stop a second click from sending it twice. The page works without it.
document.addEventListener("DOMContentLoaded", function () {
  var form = document.getElementById("ask");
  if (!form) return;
  var box = document.getElementById("q");
  form.addEventListener("submit", function () {
    var button = form.querySelector("button[type=submit]");
    if (button) button.disabled = true;
    var working = document.getElementById("working");
    if (working) working.hidden = false;
  });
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
