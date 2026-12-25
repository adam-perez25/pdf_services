// Loads pages.js or sign.js with a fake DOM, picks one file and then another
// while the first is still uploading, makes the first upload fail and prints
// what the page shows.
const fs = require("fs");
const vm = require("vm");

// An object that accepts any property access or call.
function fake() {
    const own = {};
    return new Proxy(function () {}, {
        get(_, key) {
            if (key === Symbol.toPrimitive) return () => 0;
            if (key === "then") return undefined;
            if (!(key in own)) own[key] = fake();
            return own[key];
        },
        set(_, key, value) { own[key] = value; return true; },
        apply: () => fake(),
    });
}

const elements = {};
const uploads = [];
let status = "";
const context = vm.createContext({
    document: {
        querySelector: (selector) => (elements[selector] ||= fake()),
        querySelectorAll: () => [],
        createElement: () => fake(),
        addEventListener: () => {},
    },
    window: fake(),
    fetch: () => Promise.resolve(),
    FormData: class { append() {} },
    statusSetter: () => (message) => { status = message; },
    uploadProgress: () => ({}),
    setupDropzone: () => {},
    isPdf: () => true,
    errorMessage: async () => "fallo",
    postForm: () => new Promise((resolve) => uploads.push(resolve)),
});
const [script, nameSelector] = process.argv.slice(2);
vm.runInContext(fs.readFileSync(script, "utf8"), context);

const settle = () => new Promise((resolve) => setImmediate(resolve));

(async () => {
    context.loadFile({ name: "viejo.pdf" });
    context.loadFile({ name: "nuevo.pdf" });
    uploads[0]({ ok: false });
    await settle();
    const shown = {
        selected: vm.runInContext("selectedFile && selectedFile.name", context),
        label: elements[nameSelector].textContent,
        status,
    };
    uploads[1]({ ok: true, json: async () => ({ id: "abc", pages: 2 }) });
    await settle();
    shown.documentId = vm.runInContext("documentId", context);
    console.log(JSON.stringify(shown));
})();
