import { spawn } from "node:child_process";
import { mkdtemp, readFile, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const login = "https://fastweb.it/myfastweb/accesso/login/";
const dashboard = "https://fastweb.it/myfastweb/abbonamento/consumi-power-control/";

class BrowserCaptchaRequired extends Error {}

async function waitFor(probe, timeout = 15_000) {
    const deadline = Date.now() + timeout;
    do {
        const result = await probe();
        if (result) return result;
        await sleep(250);
    } while (Date.now() < deadline);
    return null;
}

class DevTools {
    #socket;
    #nextId = 0;
    #pending = new Map();

    constructor(url) {
        this.#socket = new WebSocket(url);
        this.#socket.addEventListener("message", ({ data }) => {
            const response = JSON.parse(data);
            this.#pending.get(response.id)?.(response);
        });
    }

    async connect() {
        if (!await waitFor(() => this.#socket.readyState === WebSocket.OPEN, 5_000)) {
            throw new Error("Could not connect to the temporary browser");
        }
    }

    async call(method, params = {}) {
        const id = ++this.#nextId;
        return new Promise((resolve, reject) => {
            const timer = setTimeout(() => {
                this.#pending.delete(id);
                reject(new Error("Browser command timed out: " + method));
            }, 10_000);
            timer.unref();
            this.#pending.set(id, (response) => {
                clearTimeout(timer);
                this.#pending.delete(id);
                if (response.error) reject(new Error("Browser command failed: " + method));
                else resolve(response.result);
            });
            this.#socket.send(JSON.stringify({ id, method, params }));
        });
    }

    async evaluate(expression) {
        const result = await this.call("Runtime.evaluate", { expression, returnByValue: true });
        return result.result?.value;
    }

    close() {
        this.#socket.close();
    }
}

async function openSession(browserPath, credentials) {
    const temp = await realpath(tmpdir());
    const profile = await mkdtemp(join(temp, "fastweb-browser-"));
    let browser;
    let devtools;
    let launchError;
    try {
        browser = spawn(browserPath, [
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--remote-debugging-port=0",
            // Docker blocks Chromium's namespace sandbox; the add-on container isolates it instead.
            ...(process.env.FASTWEB_BROWSER_CONTAINER ? ["--no-sandbox", "--disable-dev-shm-usage"] : []),
            "--user-data-dir=" + profile,
            "about:blank",
        ], { stdio: "ignore", windowsHide: true });
        browser.on("error", () => { launchError = true; });
        const port = await waitFor(async () => {
            if (launchError || browser.exitCode !== null) throw new Error("Could not start Chromium");
            try {
                const data = await readFile(join(profile, "DevToolsActivePort"), "utf8");
                return Number(data.split(/\r?\n/, 1)[0]);
            } catch (error) {
                if (error.code !== "ENOENT") throw error;
                return null;
            }
        });
        if (!port) throw new Error("Chromium did not expose a local DevTools port");
        const response = await fetch("http://127.0.0.1:" + port + "/json/list", {
            signal: AbortSignal.timeout(5_000),
        });
        const target = (await response.json()).find((entry) => entry.type === "page");
        if (!target) throw new Error("Could not find the temporary browser tab");
        devtools = new DevTools(target.webSocketDebuggerUrl);
        await devtools.connect();
        await devtools.call("Page.navigate", { url: login });
        if (!await waitFor(() => devtools.evaluate(
            "location.origin === 'https://fastweb.it' && Boolean(document.querySelector('#formLogin input[name=username]') && window.loginFormSubmitOAuth)"
        ))) {
            throw new Error("MyFastweb login page unavailable");
        }
        const didSubmit = await devtools.evaluate(`
            (() => {
                if (location.origin !== "https://fastweb.it") return false;
                const [username, password] = ${JSON.stringify(credentials)};
                const form = document.getElementById("formLogin");
                form.elements.username.value = username;
                form.elements.password.value = password;
                window.loginFormSubmitOAuth();
                return true;
            })()
        `);
        if (!didSubmit) throw new Error("Could not submit the MyFastweb login form");
        const state = await waitFor(() => devtools.evaluate(`
            (() => {
                const captcha = document.querySelector(".recaptcha-container");
                if (captcha?.getClientRects().length && getComputedStyle(captcha).visibility !== "hidden") {
                    return "captcha";
                }
                if (!location.pathname.includes("/accesso/") && document.readyState === "complete") {
                    return "signed-in";
                }
                return "";
            })()
        `));
        if (state === "captcha") {
            throw new BrowserCaptchaRequired("MyFastweb requires reCAPTCHA in an interactive browser");
        }
        if (state !== "signed-in") throw new Error("MyFastweb did not open a browser session");
        await devtools.call("Page.navigate", { url: dashboard });
        const dashboardHost = await waitFor(() => devtools.evaluate(String.raw`
            ["fastweb.it", "www.fastweb.it"].includes(location.hostname) &&
            location.pathname === "/myfastweb/abbonamento/consumi-power-control/" &&
            Boolean(document.querySelector("[name=securityToken]") ||
                /securityToken\s*=/.test(document.documentElement.outerHTML)) &&
            location.hostname
        `));
        if (!dashboardHost) throw new Error("Browser session could not open the consumption dashboard");
        const endpoint = new URL(dashboard + "ajax/");
        endpoint.hostname = dashboardHost;
        const { cookies } = await devtools.call("Network.getCookies", {
            urls: [endpoint.href],
        });
        return cookies.sort((a, b) => a.path.length - b.path.length)
            .map(({ name, value }) => [name, value]);
    } finally {
        if (devtools) {
            await Promise.race([devtools.call("Browser.close").catch(() => undefined), sleep(750)]);
            devtools.close();
        }
        if (browser && browser.exitCode === null) browser.kill();
        if (dirname(profile) === temp && basename(profile).startsWith("fastweb-browser-")) {
            await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
        }
    }
}

try {
    let input = "";
    for await (const chunk of process.stdin) input += chunk;
    const { browser, username, password } = JSON.parse(input);
    const cookies = await openSession(browser, [username, password]);
    process.stdout.write(JSON.stringify(cookies));
} catch (error) {
    process.stderr.write((error instanceof Error ? error.message : "Browser session failed") + "\n");
    process.exitCode = error instanceof BrowserCaptchaRequired ? 3 : 1;
}
