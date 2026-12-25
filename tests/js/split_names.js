// Drives static/split.js with a minimal fake DOM: types in the ranges box and
// in the name fields, and prints the names shown after each step as JSON.
const fs = require("fs");
const vm = require("vm");

function element() {
    const listeners = {};
    return {
        value: "",
        hidden: false,
        textContent: "",
        addEventListener(type, listener) { listeners[type] = listener; },
        emit(type, target) { listeners[type]?.({ target: target || this, preventDefault() {} }); },
    };
}

const elements = {};
const byId = (selector) => (elements[selector] ||= element());
const rangeNames = byId("#split-range-names");
let inputs = [];
Object.defineProperty(rangeNames, "innerHTML", {
    set(html) {
        inputs = [...html.matchAll(/<input ([^>]*)>/g)].map(([, attributes]) => {
            const dataset = {};
            for (const [, name, value] of attributes.matchAll(/data-([\w-]+)="([^"]*)"/g)) {
                dataset[name.replace(/-(\w)/g, (_, letter) => letter.toUpperCase())] = value;
            }
            return { dataset, value: attributes.match(/ value="([^"]*)"/)[1] };
        });
    },
});
rangeNames.querySelectorAll = () => inputs;
byId("#split-mode").value = "ranges";

vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), {
    document: { querySelector: byId },
    statusSetter: () => () => {},
    uploadProgress: () => ({}),
    setupDropzone: () => {},
    escapeHtml: (text) => text,
});

const shown = JSON.parse(process.argv[3]).map(([action, text, index]) => {
    if (action === "ranges") {
        byId("#split-ranges").value = text;
        byId("#split-ranges").emit("input");
    } else {
        inputs[index].value = text;
        rangeNames.emit("input", inputs[index]);
    }
    return inputs.map((input) => input.value);
});
console.log(JSON.stringify(shown));
