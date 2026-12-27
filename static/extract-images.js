const imagesExtractForm = document.querySelector("#extract-images-form");
const imagesExtractInput = document.querySelector("#extract-images-input");
const imagesExtractDropzone = document.querySelector("#extract-images-dropzone");
const imagesExtractFileName = document.querySelector("#extract-images-file-name");
const imagesExtractBaseName = document.querySelector("#extract-images-base-name");
const imagesExtractStatus = document.querySelector("#extract-images-status");
const setStatus = statusSetter(imagesExtractStatus);
const progress = uploadProgress(imagesExtractStatus);
const DEFAULT_IMAGES_NAME = "imagenes";

let selectedFile = null;

imagesExtractInput.addEventListener("change", () => setImagesExtractFile(imagesExtractInput.files[0] || null));
setupDropzone(imagesExtractDropzone, (files) => setImagesExtractFile(files.find(isPdf) || null));

function setImagesExtractFile(file) {
    selectedFile = file;
    imagesExtractFileName.textContent = file ? file.name : "o arrástralo aquí";
    if (file) imagesExtractBaseName.value = file.name.replace(/\.pdf$/i, "");
}

imagesExtractForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!selectedFile) {
        setStatus("Selecciona un PDF.", true);
        return;
    }

    const baseName = imagesExtractBaseName.value.trim() || DEFAULT_IMAGES_NAME;
    const formData = new FormData();
    formData.append("file", selectedFile, selectedFile.name);
    formData.append("base_name", baseName);
    setStatus("Extrayendo las imágenes...", false);

    try {
        const response = await postForm("/api/extract-images", formData, progress);
        if (!response.ok) throw new Error(await errorMessage(response, "No se pudieron extraer las imágenes."));

        const blob = await response.blob();
        downloadBlob(blob, downloadName(response) || `${baseName}-images.zip`);

        const count = Number(response.headers.get("X-Image-Count"));
        const skipped = Number(response.headers.get("X-Skipped-Count"));
        let message = count === 1 ? "1 imagen descargada." : `${count.toLocaleString("es-ES")} imágenes descargadas.`;
        if (skipped) {
            message += skipped === 1
                ? " 1 imagen no se pudo extraer."
                : ` ${skipped.toLocaleString("es-ES")} imágenes no se pudieron extraer.`;
        }
        resetImagesExtractForm();
        setStatus(message, "done");
    } catch (error) {
        setStatus(error.message, true);
    }
});

function resetImagesExtractForm() {
    selectedFile = null;
    imagesExtractInput.value = "";
    imagesExtractFileName.textContent = "o arrástralo aquí";
    imagesExtractBaseName.value = DEFAULT_IMAGES_NAME;
}
