// Shows in the navbar whether MangaDex credentials are set
document.addEventListener("DOMContentLoaded", () => {
    const label = document.querySelector("#login-button .login-label");
    if (!label) return;

    fetch("/auth/check")
        .then(response => {
            label.textContent = response.ok ? "Logged in" : "Missing credentials";
            label.parentElement.title = "MangaDex: " + label.textContent.toLowerCase();
        })
        .catch(() => {
            label.textContent = "Offline";
        });
});
