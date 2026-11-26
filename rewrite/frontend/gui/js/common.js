// icons.svg lives next to the js folder, resolved from this script's own url so it follows the static path
const ICONS_URL = new URL("../icons.svg", document.currentScript.src).pathname;

const NO_COVER = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='100' height='150'%3E%3Crect width='100' height='150' fill='%23333'/%3E%3Ctext x='50%25' y='50%25' text-anchor='middle' fill='%23666' font-size='12'%3ENo Cover%3C/text%3E%3C/svg%3E";

// fetch() that returns parsed JSON and throws when the server answered with an error
async function requestJson(url, options = {}) {
    const response = await fetch(url, options);
    let data = null;
    try {
        data = await response.json();
    } catch (e) {
        // body was not json, the status code decides below
    }
    if (!response.ok || data?.status === "error") {
        throw new Error(data?.response || data?.message || `${response.status} ${response.statusText}`);
    }
    return data;
}

function postJson(url, body) {
    return requestJson(url, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body)
    });
}

// Creates an element. Text is always set with textContent so api data can never inject html
function el(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = text;
    return element;
}

function coverUrl(muuid, size = 256) {
    return `/api/manga/cover/${muuid}?size=${size}`;
}

function getRelationship(relationships, type) {
    return (relationships || []).find(relationship => relationship.type === type);
}

// Only allows redirects inside this app (e.g. "/library"), never to another site
function safeRedirect(path, fallback = "/") {
    return typeof path === "string" && path.startsWith("/") && !path.startsWith("//") ? path : fallback;
}

function storageGet(key, fallback) {
    try {
        const value = localStorage.getItem(key);
        return value === null ? fallback : JSON.parse(value);
    } catch (e) {
        return fallback;
    }
}

function storageSet(key, value) {
    try {
        localStorage.setItem(key, JSON.stringify(value));
    } catch (e) {
        // storage can be disabled, the pages work without it
    }
}

// <svg class="icon"><use href="icons.svg#name"></use></svg>
function icon(name, className = "") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", ("icon " + className).trim());
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `${ICONS_URL}#${name}`);
    svg.appendChild(use);
    return svg;
}

// Element with a leading icon, e.g. a button or meta line
function withIcon(tag, className, iconName, text) {
    const element = el(tag, className);
    element.append(icon(iconName), el("span", "", text));
    return element;
}

// Marks the navbar link of the current page
document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll(".navbar a.button[href]").forEach(link => {
        if (new URL(link.href).pathname === location.pathname) link.setAttribute("aria-current", "page");
    });
});
