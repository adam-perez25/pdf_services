// Field names, labels and values come from the uploaded PDF, so every element is
// built with createElement and filled with textContent / value.
const fillForm = document.querySelector("#fill-form");
const fillInput = document.querySelector("#fill-input");
const fillDropzone = document.querySelector("#fill-dropzone");
const fillFileName = document.querySelector("#fill-file-name");
const fillDetails = document.querySelector("#fill-details");
const fillFields = document.querySelector("#fill-fields");
const fillFlatten = document.querySelector("#fill-flatten");
const fillOutputName = document.querySelector("#fill-output-name");
const fillStatus = document.querySelector("#fill-status");
const setStatus = statusSetter(fillStatus);
const progress = uploadProgress(fillStatus);
const DEFAULT_OUTPUT_NAME = "documento-rellenado.pdf";
// The server refuses a form field over 1 MB.
const MAX_VALUES_BYTES = 900000;

let selectedFile = null;
// {name, read(), initial} for every editable field on screen.
let controls = [];
// Ignores the answer for a file that was replaced while it was being read.
let readToken = 0;
let busy = false;

fillInput.addEventListener("change", () => setFillFile(fillInput.files[0] || null));
setupDropzone(fillDropzone, (files) => setFillFile(files.find(isPdf) || null));

function create(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
}

async function setFillFile(file) {
    selectedFile = file;
    const token = ++readToken;
    fillFileName.textContent = file ? file.name : "o arrástralo aquí";
    clearFields();
    if (!file) return;
    fillOutputName.value = file.name.replace(/\.pdf$/i, "") + "-rellenado.pdf";

    const formData = new FormData();
    formData.append("file", file, file.name);
    setStatus("Leyendo el formulario...", false);
    try {
        const response = await postForm("/api/fill-forms/read", formData, progress);
        if (!response.ok) throw new Error(await errorMessage(response, "No se pudo leer el formulario."));
        const data = JSON.parse(await response.text());
        if (token !== readToken) return;
        showFields(data);
        setStatus("", false);
    } catch (error) {
        if (token !== readToken) return;
        selectedFile = null;
        setStatus(error.message, true);
    }
}

function clearFields() {
    controls = [];
    fillFields.replaceChildren();
    fillDetails.hidden = true;
}

function showFields(data) {
    const notes = [
        `${data.pages} ${data.pages === 1 ? "página" : "páginas"}`,
        `${data.fields.length} ${data.fields.length === 1 ? "campo" : "campos"}`,
    ];
    if (data.signed) notes.push("Tiene firmas digitales: dejarán de ser válidas al guardar.");
    if (data.xfa) notes.push("Incluye datos XFA, que se quitan para que todos los lectores muestren tus respuestas.");
    fillDetails.textContent = notes.join(" · ");
    fillDetails.hidden = false;
    data.fields.forEach((field, index) => fillFields.append(buildField(field, index)));
}

function fieldTitle(field) {
    return `${field.label} (pág. ${field.page}${field.read_only ? ", solo lectura" : ""})`;
}

function register(field, read) {
    if (!field.read_only) controls.push({ name: field.name, read, initial: JSON.stringify(read()) });
}

function checkLine(type, text, checked, disabled) {
    const label = create("label", "check-field");
    const input = create("input");
    input.type = type;
    input.checked = checked;
    input.disabled = disabled;
    label.append(input, create("span", "", text));
    return { label, input };
}

function buildField(field, index) {
    if (field.type === "checkbox") {
        const box = create("div", "fill-field");
        const { label, input } = checkLine("checkbox", fieldTitle(field), field.value, field.read_only);
        box.append(label);
        register(field, () => input.checked);
        return box;
    }
    if (field.type === "radio") {
        const group = create("fieldset", "fill-field");
        group.append(create("legend", "", fieldTitle(field)));
        const choices = field.can_clear ? [{ value: "", label: "Ninguna" }, ...field.options] : field.options;
        const inputs = choices.map((option) => {
            const { label, input } = checkLine("radio", option.label, option.value === field.value, field.read_only);
            input.name = `fill-radio-${index}`;
            input.value = option.value;
            group.append(label);
            return input;
        });
        register(field, () => inputs.find((input) => input.checked)?.value ?? field.value);
        return group;
    }

    const wrapper = create("label", "name-field fill-field");
    wrapper.append(create("span", "", fieldTitle(field)));
    let control;
    if (field.type === "choice" && !field.editable) {
        control = create("select");
        control.multiple = field.multi;
        const selected = field.multi ? field.value : [field.value];
        const options = [...field.options];
        // A current value outside the list stays selectable, so it is not lost.
        selected.forEach((value) => {
            if (value && !options.some((option) => option.value === value)) options.push({ value, label: value });
        });
        if (!field.multi) options.unshift({ value: "", label: "(sin elegir)" });
        options.forEach((option) => {
            const item = new Option(option.label, option.value);
            item.selected = selected.includes(option.value);
            control.append(item);
        });
    } else {
        control = create(field.type === "multiline" ? "textarea" : "input");
        if (field.type !== "multiline") control.type = field.password ? "password" : "text";
        if (field.max_length) control.maxLength = field.max_length;
        control.value = field.value;
        if (field.type === "choice") {
            // Editable list: the options are suggestions, any text is allowed.
            const list = create("datalist");
            list.id = `fill-options-${index}`;
            field.options.forEach((option) => list.append(new Option(option.label, option.value)));
            control.setAttribute("list", list.id);
            wrapper.append(list);
        }
    }
    control.disabled = field.read_only;
    wrapper.append(control);
    register(field, () => (field.multi ? [...control.selectedOptions].map((option) => option.value) : control.value));
    return wrapper;
}

// Only what the user changed is sent; everything else keeps its look.
function changedValues() {
    return Object.fromEntries(
        controls
            .map((control) => [control.name, control.read(), control.initial])
            .filter(([, value, initial]) => JSON.stringify(value) !== initial)
            .map(([name, value]) => [name, value]),
    );
}

fillForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    if (!selectedFile || !fillFields.childElementCount) {
        setStatus("Selecciona un PDF con un formulario.", true);
        return;
    }
    const name = fillOutputName.value.trim();
    if (!name) {
        setStatus("Escribe un nombre para el PDF resultante.", true);
        fillOutputName.focus();
        return;
    }
    const values = JSON.stringify(changedValues());
    if (new Blob([values]).size > MAX_VALUES_BYTES) {
        setStatus("Hay demasiado texto en el formulario.", true);
        return;
    }

    const formData = new FormData();
    formData.append("file", selectedFile, selectedFile.name);
    formData.append("values", values);
    formData.append("flatten", fillFlatten.checked ? "true" : "false");
    formData.append("output_name", name);
    setStatus("Rellenando el formulario...", false);
    busy = true;

    try {
        const response = await postForm("/api/fill-forms", formData, progress);
        if (!response.ok) throw new Error(await errorMessage(response, "No se pudo rellenar el formulario."));

        downloadBlob(await response.blob(), withPdfExtension(name));
        setStatus("Formulario rellenado. PDF descargado.", "done");
        resetFillForm();
    } catch (error) {
        setStatus(error.message, true);
    } finally {
        busy = false;
    }
});

function resetFillForm() {
    selectedFile = null;
    readToken++;
    fillInput.value = "";
    fillFileName.textContent = "o arrástralo aquí";
    fillOutputName.value = DEFAULT_OUTPUT_NAME;
    fillFlatten.checked = false;
    clearFields();
}
