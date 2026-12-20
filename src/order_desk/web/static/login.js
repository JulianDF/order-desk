import { request } from "./api.js";

const $ = (id) => document.getElementById(id);

async function loadBrand() {
  try {
    const res = await request("/brand.json");
    if (!res.ok) return;
    const brand = await res.json();
    $("brand-name").textContent = brand.name;
    $("brand-tagline").textContent = brand.tagline;
    $("brand-logo").src = brand.logo_url;
    document.title = `${brand.name} order desk: log in`;
  } catch {
    /* the page still works without the brand kit */
  }
}

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target));
  $("error").textContent = "";
  try {
    const res = await request("/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
    if (res.ok) location.href = "/";
    else if (res.status === 429) $("error").textContent = "Too many attempts. Wait a minute and try again.";
    else $("error").textContent = "Invalid username or password.";
  } catch {
    $("error").textContent = "Could not reach the server.";
  }
});

loadBrand();
