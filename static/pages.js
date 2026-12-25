const pagesFileInput = document.querySelector("#pages-file-input");
const pagesDropzone = document.querySelector("#pages-dropzone");
const pagesFileName = document.querySelector("#pages-file-name");
const pagesToolbar = document.querySelector("#pages-toolbar");
const pagesReset = document.querySelector("#pages-reset");
const pagesEmpty = document.querySelector("#pages-empty");
const pageGrid = document.querySelector("#page-grid");
const pagesHelp = document.querySelector("#pages-help");
const pageCount = document.querySelector("#page-count");
const pagesForm = document.querySelector("#pages-form");
const pagesOutputName = document.querySelector("#pages-output-name");
const pagesStatus = document.querySelector("#pages-status");
const setStatus = statusSetter(pagesStatus);
const progress = uploadProgress(pagesStatus);
const pagePreview = document.querySelector("#page-preview");
const pagePreviewTitle = document.querySelector("#page-preview-title");
const pagePreviewPosition = document.querySelector("#page-preview-position");
const pagePreviewImage = document.querySelector("#page-preview-image");

const THUMBNAIL_WIDTH = 300;
const PREVIEW_WIDTH = 1400;

// The PDF is uploaded once; thumbnails, previews and the final save use its id.
let selectedFile = null;
let documentId = null;
let documentPages = 0;
let documentExpired = false;
let reuploading = null;
let pages = [];
let drag = null;
let suppressClick = false;
let previewIndex = null;

pagesFileInput.addEventListener("change", () => {
    if (pagesFileInput.files[0]) loadFile(pagesFileInput.files[0]);
});

setupDropzone(pagesDropzone, (files) => {
    const file = files.find(isPdf);
    if (file) loadFile(file);
});

pagesToolbar.querySelectorAll("[data-rotate-all]").forEach((button) => {
    button.addEventListener("click", () => {
        const degrees = Number(button.dataset.rotateAll);
        pages.forEach((page) => { page.rotation += degrees; });
        renderPages();
    });
});

pagesReset.addEventListener("click", () => {
    resetPages();
    renderPages();
});

async function loadFile(file) {
    selectedFile = file;
    discardDocument();
    documentExpired = false;
    pagesFileName.textContent = file.name;
    pagesOutputName.value = file.name.replace(/\.pdf$/i, "") + "-edited.pdf";
    documentPages = 0;
    pages = [];
    renderPages();
    setStatus("Subiendo el documento...", false);

    try {
        const uploaded = await uploadDocument(file);
        if (selectedFile !== file) {
            deleteDocument(uploaded.id);
            return;
        }

        documentId = uploaded.id;
        documentPages = uploaded.pages;
        resetPages();
        renderPages();
        setStatus("", false);
    } catch (error) {
        // The user may have picked another file while this one was uploading.
        if (selectedFile !== file) return;
        selectedFile = null;
        pagesFileName.textContent = "o arrástralo aquí";
        setStatus(error.message, true);
    }
}

async function uploadDocument(file) {
    const formData = new FormData();
    formData.append("file", file, file.name);
    const response = await postForm("/api/documents", formData, progress);
    if (!response.ok) throw new Error(await errorMessage(response, "No se pudo leer el PDF."));
    return response.json();
}

// The server deletes its copy after each download, after 30 minutes without
// use and on restart. The file is only sent again when the user actually keeps
// editing, never just because a thumbnail scrolled into view, so a finished
// document does not linger on the server.
function reuploadDocument() {
    if (!reuploading) {
        const file = selectedFile;
        reuploading = uploadDocument(file).then((uploaded) => {
            if (selectedFile !== file) {
                deleteDocument(uploaded.id);
                return;
            }
            documentId = uploaded.id;
            documentExpired = false;
        }).finally(() => { reuploading = null; });
    }
    return reuploading;
}

function reuploadIfExpired() {
    if (!documentExpired || !selectedFile || reuploading) return;
    reuploadDocument().then(() => {
        renderPages();
        if (pagePreview.open) renderPreview();
    }).catch((error) => setStatus(error.message, true));
}

function deleteDocument(id) {
    fetch(`/api/documents/${id}`, { method: "DELETE", keepalive: true }).catch(() => {});
}

function discardDocument() {
    if (documentId) deleteDocument(documentId);
    documentId = null;
}

window.addEventListener("pagehide", discardDocument);
window.addEventListener("pageshow", async (event) => {
    if (!event.persisted || !selectedFile) return;
    documentExpired = true;
    reuploadIfExpired();
});

function pageImageUrl(page, width) {
    return `/api/documents/${documentId}/pages/${page}?width=${width}`;
}

function resetPages() {
    pages = Array.from({ length: documentPages }, (_, index) => ({ page: index + 1, rotation: 0 }));
}

function renderPages() {
    pageGrid.innerHTML = "";
    pagesEmpty.hidden = pages.length > 0;
    pagesEmpty.textContent = selectedFile && documentPages > 0
        ? "Has eliminado todas las páginas. Pulsa Restablecer para recuperarlas."
        : "Selecciona un PDF para ver sus páginas.";
    pagesToolbar.hidden = documentPages === 0;
    pagesHelp.hidden = pages.length < 2;
    const removed = documentPages - pages.length;
    pageCount.textContent = `${pages.length} ${pages.length === 1 ? "página" : "páginas"}`
        + (removed > 0 ? ` · ${removed} eliminada${removed === 1 ? "" : "s"}` : "");

    pages.forEach((page, index) => {
        const item = document.createElement("li");
        item.className = "page-card";
        item.dataset.index = index;
        item.innerHTML = `
            <button class="page-thumb" type="button" aria-label="Ampliar página ${page.page}" data-label="pág. ${page.page}">
                <img src="${pageImageUrl(page.page, THUMBNAIL_WIDTH)}" alt="Página ${page.page}" loading="lazy">
            </button>
            <div class="page-meta">
                <span class="file-number">${String(index + 1).padStart(2, "0")}</span>
                <small>pág. ${page.page}</small>
            </div>
            <div class="page-actions">
                <button class="move-button" type="button" data-action="left" aria-label="Mover página ${page.page} antes">&#8592;</button>
                <button class="move-button" type="button" data-action="right" aria-label="Mover página ${page.page} después">&#8594;</button>
                <button class="move-button" type="button" data-action="ccw" aria-label="Girar página ${page.page} a la izquierda">&#8634;</button>
                <button class="move-button" type="button" data-action="cw" aria-label="Girar página ${page.page} a la derecha">&#8635;</button>
                <button class="remove-button" type="button" data-action="remove" aria-label="Eliminar página ${page.page}">&times;</button>
            </div>
        `;
        item.querySelector(".page-meta").prepend(dragHandle(`Mover página ${page.page}`));
        // Set from script: the Content-Security-Policy blocks inline style attributes.
        item.querySelector(".page-thumb img").style.transform = `rotate(${page.rotation}deg)`;

        item.querySelector(".page-thumb img").addEventListener("error", async (event) => {
            const thumb = event.target.parentElement;
            thumb.classList.add("is-unavailable");
            const failedId = documentId;
            const check = await fetch(event.target.src);
            if (check.status === 410 && documentId === failedId) documentExpired = true;
        }, { once: true });
        item.addEventListener("pointerdown", (event) => startDrag(event, item));
        item.querySelector(".page-thumb").addEventListener("click", () => {
            if (!suppressClick) openPreview(index);
        });
        item.querySelector('[data-action="left"]').addEventListener("click", () => movePage(index, index - 1));
        item.querySelector('[data-action="right"]').addEventListener("click", () => movePage(index, index + 1));
        item.querySelector('[data-action="ccw"]').addEventListener("click", () => rotatePage(index, -90));
        item.querySelector('[data-action="cw"]').addEventListener("click", () => rotatePage(index, 90));
        item.querySelector('[data-action="remove"]').addEventListener("click", () => {
            pages.splice(index, 1);
            renderPages();
        });
        pageGrid.appendChild(item);
    });

    // Every edit re-renders the grid, so this is where an expired document
    // comes back once the user continues working.
    reuploadIfExpired();
}

function movePage(fromIndex, toIndex) {
    if (fromIndex === null || toIndex < 0 || toIndex >= pages.length || fromIndex === toIndex) return;
    const [page] = pages.splice(fromIndex, 1);
    pages.splice(toIndex, 0, page);
    renderPages();
}

// Keyboard reordering on a page's handle: left/up moves it earlier,
// right/down later, and the focus follows the page.
const pagesAnnouncer = document.createElement("p");
pagesAnnouncer.className = "visually-hidden";
pagesAnnouncer.setAttribute("aria-live", "assertive");
pageGrid.after(pagesAnnouncer);

pageGrid.addEventListener("keydown", (event) => {
    const handle = event.target.closest?.(".drag-handle");
    const offset = { ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1 }[event.key];
    if (!handle || !offset) return;
    event.preventDefault();
    const from = Number(handle.closest(".page-card").dataset.index);
    const to = from + offset;
    if (to < 0 || to >= pages.length) return;
    movePage(from, to);
    pageGrid.querySelector(`.page-card[data-index="${to}"] .drag-handle`)?.focus();
    pagesAnnouncer.textContent = `Página ${pages[to].page}: posición ${to + 1} de ${pages.length}.`;
});

function rotatePage(index, degrees) {
    pages[index].rotation += degrees;
    renderPages();
}

// Drag to reorder with pointer events so it works with both mouse and touch.
// A mouse drag starts after a small movement; a touch drag needs a short
// press-and-hold so normal swipes still scroll the page.
const DRAG_THRESHOLD = 6;
const TOUCH_HOLD_MS = 250;
const EDGE_SCROLL_ZONE = 70;

function startDrag(event, item) {
    if (drag || event.button !== 0 || event.target.closest(".page-actions")) return;
    drag = {
        item,
        pointerId: event.pointerId,
        isTouch: event.pointerType !== "mouse",
        startX: event.clientX,
        startY: event.clientY,
        x: event.clientX,
        y: event.clientY,
        active: false,
        ghost: null,
        holdTimer: null,
        scrollFrame: null,
    };
    // The handle drags at once; elsewhere on the card a touch needs a hold.
    if (event.target.closest(".drag-handle")) {
        event.preventDefault();
        activateDrag();
    } else if (drag.isTouch) {
        drag.holdTimer = setTimeout(activateDrag, TOUCH_HOLD_MS);
    }
    document.addEventListener("pointermove", moveDrag);
    document.addEventListener("pointerup", endDrag);
    document.addEventListener("pointercancel", cancelDrag);
}

function activateDrag() {
    const rect = drag.item.getBoundingClientRect();
    drag.offsetX = drag.startX - rect.left;
    drag.offsetY = drag.startY - rect.top;
    drag.ghost = drag.item.cloneNode(true);
    drag.ghost.classList.add("page-ghost");
    drag.ghost.style.width = `${rect.width}px`;
    document.body.appendChild(drag.ghost);
    drag.item.classList.add("is-placeholder");
    document.body.classList.add("is-reordering");
    drag.active = true;
    if (navigator.vibrate && drag.isTouch) navigator.vibrate(15);
    positionGhost();
    drag.scrollFrame = requestAnimationFrame(autoScroll);
}

function moveDrag(event) {
    if (event.pointerId !== drag.pointerId) return;
    drag.x = event.clientX;
    drag.y = event.clientY;
    const distance = Math.hypot(drag.x - drag.startX, drag.y - drag.startY);

    if (!drag.active) {
        if (drag.isTouch && distance > DRAG_THRESHOLD) cancelDrag();
        else if (!drag.isTouch && distance > DRAG_THRESHOLD) activateDrag();
        return;
    }

    event.preventDefault();
    positionGhost();
    placeAtPointer();
}

function positionGhost() {
    drag.ghost.style.transform = `translate(${drag.x - drag.offsetX}px, ${drag.y - drag.offsetY}px) rotate(2deg)`;
}

function placeAtPointer() {
    const target = document.elementFromPoint(drag.x, drag.y)?.closest(".page-card");
    if (!target || target === drag.item || target.parentElement !== pageGrid) return;
    const cards = [...pageGrid.children];
    const movingForward = cards.indexOf(target) > cards.indexOf(drag.item);
    pageGrid.insertBefore(drag.item, movingForward ? target.nextSibling : target);
}

function autoScroll() {
    if (!drag?.active) return;
    if (drag.y < EDGE_SCROLL_ZONE) window.scrollBy(0, -12);
    else if (drag.y > window.innerHeight - EDGE_SCROLL_ZONE) window.scrollBy(0, 12);
    placeAtPointer();
    drag.scrollFrame = requestAnimationFrame(autoScroll);
}

function endDrag(event) {
    if (event.pointerId !== drag.pointerId) return;
    const wasActive = drag.active;
    const newOrder = [...pageGrid.children].map((card) => pages[Number(card.dataset.index)]);
    finishDrag();
    if (!wasActive) return;

    // The click that follows pointerup must not open the preview.
    suppressClick = true;
    setTimeout(() => { suppressClick = false; }, 0);
    pages = newOrder;
    renderPages();
}

function cancelDrag() {
    const wasActive = drag.active;
    finishDrag();
    if (wasActive) renderPages();
}

function finishDrag() {
    clearTimeout(drag.holdTimer);
    cancelAnimationFrame(drag.scrollFrame);
    drag.ghost?.remove();
    drag.item.classList.remove("is-placeholder");
    document.body.classList.remove("is-reordering");
    document.removeEventListener("pointermove", moveDrag);
    document.removeEventListener("pointerup", endDrag);
    document.removeEventListener("pointercancel", cancelDrag);
    drag = null;
}

pageGrid.addEventListener("click", (event) => {
    if (!suppressClick) return;
    event.preventDefault();
    event.stopPropagation();
}, true);

// Stop the page from scrolling under a touch drag; this listener must not be passive.
document.addEventListener("touchmove", (event) => {
    if (drag?.active) event.preventDefault();
}, { passive: false });
pageGrid.addEventListener("contextmenu", (event) => {
    if (drag) event.preventDefault();
});

function openPreview(index) {
    previewIndex = index;
    renderPreview();
    if (!pagePreview.open) pagePreview.showModal();
}

function renderPreview() {
    const page = pages[previewIndex];
    pagePreviewTitle.textContent = `Página ${page.page}`;
    pagePreviewPosition.textContent = `POSICIÓN ${previewIndex + 1} DE ${pages.length}`;
    pagePreviewImage.alt = `Página ${page.page}`;
    pagePreviewImage.style.transform = `rotate(${page.rotation}deg)`;
    pagePreviewImage.classList.toggle("is-sideways", Math.abs(page.rotation / 90) % 2 === 1);
    pagePreview.querySelector('[data-preview="prev"]').disabled = previewIndex === 0;
    pagePreview.querySelector('[data-preview="next"]').disabled = previewIndex === pages.length - 1;

    // Show the (already cached) thumbnail straight away and swap in the sharp
    // render once the browser has it; both are cached by URL.
    const previewUrl = pageImageUrl(page.page, PREVIEW_WIDTH);
    pagePreviewImage.src = pageImageUrl(page.page, THUMBNAIL_WIDTH);
    const sharp = new Image();
    sharp.addEventListener("load", () => {
        if (pagePreview.open && pages[previewIndex] === page) pagePreviewImage.src = previewUrl;
    });
    sharp.addEventListener("error", async () => {
        const failedId = documentId;
        const check = await fetch(previewUrl);
        if (check.status !== 410 || documentId !== failedId) return;
        documentExpired = true;
        reuploadIfExpired();
    }, { once: true });
    sharp.src = previewUrl;
    reuploadIfExpired();
}

pagePreview.querySelector('[data-preview="prev"]').addEventListener("click", () => {
    if (previewIndex > 0) openPreview(previewIndex - 1);
});
pagePreview.querySelector('[data-preview="next"]').addEventListener("click", () => {
    if (previewIndex < pages.length - 1) openPreview(previewIndex + 1);
});
pagePreview.querySelector('[data-preview="ccw"]').addEventListener("click", () => {
    rotatePage(previewIndex, -90);
    renderPreview();
});
pagePreview.querySelector('[data-preview="cw"]').addEventListener("click", () => {
    rotatePage(previewIndex, 90);
    renderPreview();
});
document.querySelector("#page-preview-close").addEventListener("click", () => pagePreview.close());
pagePreview.addEventListener("click", (event) => {
    if (event.target === pagePreview) pagePreview.close();
});
pagePreview.addEventListener("keydown", (event) => {
    if (event.key === "ArrowLeft" && previewIndex > 0) openPreview(previewIndex - 1);
    if (event.key === "ArrowRight" && previewIndex < pages.length - 1) openPreview(previewIndex + 1);
});

pagesForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!selectedFile || !documentId) {
        setStatus("Selecciona un PDF.", true);
        return;
    }
    if (pages.length === 0) {
        setStatus("El PDF debe conservar al menos una página.", true);
        return;
    }

    const name = pagesOutputName.value.trim();
    if (!name) {
        setStatus("Escribe un nombre para el PDF resultante.", true);
        pagesOutputName.focus();
        return;
    }

    const formData = new FormData();
    formData.append("pages", JSON.stringify(pages.map((page) => ({
        page: page.page,
        rotation: ((page.rotation % 360) + 360) % 360,
    }))));
    formData.append("output_name", name);
    setStatus("Guardando cambios...", false);

    try {
        const save = () => fetch(`/api/documents/${documentId}/edit`, { method: "POST", body: formData });
        let response = await save();
        if (response.status === 410) {
            await reuploadDocument();
            response = await save();
        }
        if (!response.ok) throw new Error(await errorMessage(response, "No se pudo crear el PDF."));
        // The server deleted its copy as part of the download.
        documentExpired = true;

        downloadBlob(await response.blob(), withPdfExtension(name));
        setStatus("PDF creado y descargado.", "done");
    } catch (error) {
        setStatus(error.message, true);
    }
});

renderPages();
