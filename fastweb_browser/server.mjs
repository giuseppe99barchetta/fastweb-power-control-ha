// Internal HTTP endpoint used by the Fastweb Power Control integration.
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";

const helper = fileURLToPath(new URL("./fastweb_browser_session.mjs", import.meta.url));
const browser = process.env.FASTWEB_BROWSER || "/usr/bin/chromium-browser";
const port = 8099;
const maxBody = 4096;
let busy = false;

function renew(username, password) {
    return new Promise((resolve) => {
        const child = spawn(process.execPath, [helper], { stdio: ["pipe", "pipe", "pipe"] });
        let out = "";
        let err = "";
        const timer = setTimeout(() => child.kill("SIGKILL"), 120_000);
        child.stdout.on("data", (data) => { out += data; });
        child.stderr.on("data", (data) => { err += data; });
        child.on("close", (code) => {
            clearTimeout(timer);
            if (code === 3) {
                console.warn("MyFastweb asked for reCAPTCHA");
                return resolve({ status: "recaptcha" });
            }
            if (code === 0) {
                try {
                    const cookie = JSON.parse(out).map(([name, value]) => name + "=" + value).join("; ");
                    if (cookie) {
                        console.log("Browser session renewed");
                        return resolve({ status: "ok", cookie });
                    }
                } catch {
                    // Fall through to a failed result.
                }
            }
            // The helper prints only generic messages, never credentials or cookies.
            console.warn("Browser renewal failed: " + (err.trim().split("\n")[0] || "exit " + code));
            resolve({ status: "failed" });
        });
        child.stdin.end(JSON.stringify({ browser, username, password }));
    });
}

function reply(response, code, body) {
    response.writeHead(code, { "Content-Type": "application/json" });
    response.end(JSON.stringify(body));
}

createServer(async (request, response) => {
    if (request.method !== "POST" || request.url !== "/session") return reply(response, 404, { status: "failed" });
    let body = "";
    for await (const chunk of request) {
        body += chunk;
        if (body.length > maxBody) return reply(response, 413, { status: "failed" });
    }
    let credentials;
    try {
        credentials = JSON.parse(body);
    } catch {
        credentials = null;
    }
    const { username, password } = credentials ?? {};
    if (typeof username !== "string" || typeof password !== "string" || !username || !password) {
        return reply(response, 400, { status: "failed" });
    }
    if (busy) return reply(response, 429, { status: "busy" });
    busy = true;
    try {
        reply(response, 200, await renew(username, password));
    } finally {
        busy = false;
    }
}).listen(port, () => console.log("Fastweb browser ready on port " + port));
