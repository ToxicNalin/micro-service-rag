// Entry point, loaded by index.html as a module. For now it only shows the auth view; restoring the
// session, the login/register forms and the app view are wired up with js/auth.js.
import { $, $$, toast } from "./ui.js";

/** Show the login/register screen and hide the app. */
export function showAuth() {
  $("#app-view").hidden = true;
  $("#auth-view").hidden = false;
  document.body.classList.remove("is-admin");
}

/** Start the UI. */
export function boot() {
  // the forms have no handlers yet: never let the browser submit them itself
  for (const form of $$("#auth-view form")) {
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      toast("Signing in isn't available yet.", "warning");
    });
  }
  showAuth();
}

boot();
