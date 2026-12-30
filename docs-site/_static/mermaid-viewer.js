/* Interactive pan, zoom, and fullscreen viewer for Mermaid diagrams.
 *
 * Loaded at priority 100 (before sphinxcontrib-mermaid's module script at 500)
 * so we pin data-theme="light" before Mermaid inspects prefers-color-scheme
 * on light-only sphinx_rtd_theme pages.
 */
(function () {
    "use strict";

    // sphinx_rtd_theme is a light-canvas theme; prevent sphinxcontrib-mermaid
    // from switching diagrams to dark mode when the OS prefers dark mode.
    if (!document.documentElement.getAttribute("data-theme")) {
        document.documentElement.setAttribute("data-theme", "light");
    }

    var MIN_ZOOM = 0.25;
    var MAX_ZOOM = 12.0;

    function clamp(val, lo, hi) {
        return Math.max(lo, Math.min(hi, val));
    }

    function parseViewBox(svg) {
        var raw = svg.getAttribute("viewBox");
        if (raw) {
            var parts = raw.trim().split(/[\s,]+/).map(Number);
            if (parts.length === 4 && parts.every(Number.isFinite) && parts[2] > 0 && parts[3] > 0) {
                return { x: parts[0], y: parts[1], w: parts[2], h: parts[3] };
            }
        }
        try {
            var bbox = svg.getBBox();
            if (bbox && bbox.width > 0 && bbox.height > 0) {
                var pad = 8;
                return {
                    x: bbox.x - pad,
                    y: bbox.y - pad,
                    w: bbox.width + pad * 2,
                    h: bbox.height + pad * 2,
                };
            }
        } catch (_err) {
            // Fallback below
        }
        var rect = svg.getBoundingClientRect();
        return {
            x: 0,
            y: 0,
            w: Math.max(rect.width || 800, 100),
            h: Math.max(rect.height || 400, 100),
        };
    }

    function headingText(heading) {
        var clone = heading.cloneNode(true);
        clone.querySelectorAll(".headerlink").forEach(function (a) {
            a.remove();
        });
        return clone.textContent.replace(/[¶#]\s*$/, "").trim();
    }

    function findDiagramTitle(el) {
        var node = el;
        while (node && node !== document.body) {
            var prev = node.previousElementSibling;
            while (prev) {
                if (/^H[1-6]$/.test(prev.tagName)) {
                    return headingText(prev);
                }
                var nested = prev.querySelectorAll("h1, h2, h3, h4, h5, h6");
                if (nested.length > 0) {
                    return headingText(nested[nested.length - 1]);
                }
                prev = prev.previousElementSibling;
            }
            node = node.parentElement;
        }
        return "Diagram";
    }

    function cloneSvgWithUniqueIds(sourceSvg, suffix) {
        var clone = sourceSvg.cloneNode(true);
        var origId = clone.getAttribute("id");
        if (!origId) {
            return clone;
        }
        var nextId = origId + suffix;
        var escaped = origId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        var idPrefixRe = new RegExp(escaped, "g");

        clone.setAttribute("id", nextId);
        clone.querySelectorAll("[id]").forEach(function (el) {
            var id = el.getAttribute("id");
            if (id && id.indexOf(origId) !== -1) {
                el.setAttribute("id", id.replace(idPrefixRe, nextId));
            }
        });
        var refAttrs = ["href", "xlink:href", "marker-start", "marker-mid", "marker-end", "clip-path", "mask", "filter", "fill", "stroke", "style"];
        clone.querySelectorAll("*").forEach(function (el) {
            for (var i = 0; i < refAttrs.length; i++) {
                var attr = refAttrs[i];
                var val = el.getAttribute(attr);
                if (val && val.indexOf(origId) !== -1) {
                    el.setAttribute(attr, val.replace(idPrefixRe, nextId));
                }
            }
        });
        clone.querySelectorAll("style").forEach(function (styleEl) {
            if (styleEl.textContent && styleEl.textContent.indexOf(origId) !== -1) {
                styleEl.textContent = styleEl.textContent.replace(idPrefixRe, nextId);
            }
        });
        return clone;
    }

    function PanZoomController(stage, svg, orig, options) {
        this.stage = stage;
        this.svg = svg;
        this.orig = { x: orig.x, y: orig.y, w: orig.w, h: orig.h };
        this.options = Object.assign(
            {
                pad: 1.06,
                maxInitialScale: 1.25,
                requireModifierForWheel: false,
                onChange: null,
            },
            options || {}
        );

        this.fit = { x: orig.x, y: orig.y, w: orig.w, h: orig.h };
        this.cur = { x: orig.x, y: orig.y, w: orig.w, h: orig.h };
        this.zoom = 1.0;
        this.userInteracted = false;
        this.pointers = new Map();
        this.lastPinchDist = null;
        this.lastPinchMid = null;
        this.destroyed = false;

        this.svg.removeAttribute("width");
        this.svg.removeAttribute("height");
        this.svg.setAttribute("preserveAspectRatio", "xMidYMid meet");
        this.svg.style.width = "100%";
        this.svg.style.height = "100%";
        this.svg.style.maxWidth = "none";
        this.svg.style.maxHeight = "none";
        this.svg.style.display = "block";

        this._bindEvents();
        this.recomputeFit(true);
    }

    PanZoomController.prototype._stageSize = function () {
        var rect = this.stage.getBoundingClientRect();
        return { w: rect.width, h: rect.height, left: rect.left, top: rect.top };
    };

    PanZoomController.prototype.recomputeFit = function (resetToFit) {
        var sz = this._stageSize();
        if (sz.w < 10 || sz.h < 10) {
            return;
        }

        var prevCenterX = this.cur.x + this.cur.w / 2;
        var prevCenterY = this.cur.y + this.cur.h / 2;

        var stageAspect = sz.w / sz.h;
        var paddedW = this.orig.w * this.options.pad;
        var paddedH = this.orig.h * this.options.pad;
        var contentAspect = paddedW / paddedH;

        var fitW;
        var fitH;
        if (contentAspect > stageAspect) {
            fitW = paddedW;
            fitH = fitW / stageAspect;
        } else {
            fitH = paddedH;
            fitW = fitH * stageAspect;
        }

        // Prevent compact diagrams from blowing up past comfortable reading scale on initial fit
        var minFitW = sz.w / this.options.maxInitialScale;
        if (fitW < minFitW) {
            fitW = minFitW;
            fitH = fitW / stageAspect;
        }

        this.fit = {
            x: this.orig.x + (this.orig.w - fitW) / 2,
            y: this.orig.y + (this.orig.h - fitH) / 2,
            w: fitW,
            h: fitH,
        };

        if (resetToFit || !this.userInteracted) {
            this.zoom = 1.0;
            this.cur = { x: this.fit.x, y: this.fit.y, w: this.fit.w, h: this.fit.h };
        } else {
            this.cur.w = this.fit.w / this.zoom;
            this.cur.h = this.fit.h / this.zoom;
            this.cur.x = prevCenterX - this.cur.w / 2;
            this.cur.y = prevCenterY - this.cur.h / 2;
            this._clampPan();
        }
        this._apply();
    };

    PanZoomController.prototype._clampPan = function () {
        var marginX = this.orig.w * 0.1;
        var marginY = this.orig.h * 0.1;
        var minX = this.orig.x + marginX - this.cur.w;
        var maxX = this.orig.x + this.orig.w - marginX;
        var minY = this.orig.y + marginY - this.cur.h;
        var maxY = this.orig.y + this.orig.h - marginY;
        this.cur.x = clamp(this.cur.x, minX, maxX);
        this.cur.y = clamp(this.cur.y, minY, maxY);
    };

    PanZoomController.prototype._apply = function () {
        this.svg.setAttribute(
            "viewBox",
            this.cur.x.toFixed(2) +
                " " +
                this.cur.y.toFixed(2) +
                " " +
                this.cur.w.toFixed(2) +
                " " +
                this.cur.h.toFixed(2)
        );
        if (typeof this.options.onChange === "function") {
            var sz = this._stageSize();
            var nativeScale = sz.w > 0 ? sz.w / this.cur.w : 1;
            this.options.onChange({
                zoom: this.zoom,
                nativeScale: nativeScale,
            });
        }
    };

    PanZoomController.prototype.reset = function () {
        this.userInteracted = false;
        this.recomputeFit(true);
    };

    PanZoomController.prototype.setActualSize = function () {
        var sz = this._stageSize();
        if (sz.w < 10 || sz.h < 10) {
            return;
        }
        this.userInteracted = true;
        var targetZoom = clamp(this.fit.w / sz.w, MIN_ZOOM, MAX_ZOOM);
        this.zoom = targetZoom;
        this.cur.w = this.fit.w / this.zoom;
        this.cur.h = this.fit.h / this.zoom;
        this.cur.x = this.orig.x + (this.orig.w - this.cur.w) / 2;
        this.cur.y = this.orig.y + (this.orig.h - this.cur.h) / 2;
        this._clampPan();
        this._apply();
    };

    PanZoomController.prototype.zoomAt = function (factor, clientX, clientY) {
        var sz = this._stageSize();
        if (sz.w < 10 || sz.h < 10) {
            return;
        }
        var fx = clientX !== undefined ? clamp((clientX - sz.left) / sz.w, 0, 1) : 0.5;
        var fy = clientY !== undefined ? clamp((clientY - sz.top) / sz.h, 0, 1) : 0.5;

        var anchorX = this.cur.x + fx * this.cur.w;
        var anchorY = this.cur.y + fy * this.cur.h;

        var nextZoom = clamp(this.zoom * factor, MIN_ZOOM, MAX_ZOOM);
        if (Math.abs(nextZoom - this.zoom) < 1e-4) {
            return;
        }
        this.userInteracted = true;
        this.zoom = nextZoom;
        this.cur.w = this.fit.w / this.zoom;
        this.cur.h = this.fit.h / this.zoom;
        this.cur.x = anchorX - fx * this.cur.w;
        this.cur.y = anchorY - fy * this.cur.h;
        this._clampPan();
        this._apply();
    };

    PanZoomController.prototype.panByPixels = function (dxPx, dyPx) {
        var sz = this._stageSize();
        if (sz.w < 10 || sz.h < 10) {
            return;
        }
        this.userInteracted = true;
        var scale = this.cur.w / sz.w;
        this.cur.x -= dxPx * scale;
        this.cur.y -= dyPx * scale;
        this._clampPan();
        this._apply();
    };

    PanZoomController.prototype._bindEvents = function () {
        var self = this;

        this._onWheel = function (e) {
            if (self.options.requireModifierForWheel && !e.ctrlKey && !e.metaKey) {
                return;
            }
            e.preventDefault();
            var dy = e.deltaMode === 1 ? e.deltaY * 24 : e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY;
            var factor = Math.exp(-clamp(dy, -240, 240) * 0.0022);
            self.zoomAt(factor, e.clientX, e.clientY);
        };

        this._onPointerDown = function (e) {
            if (e.pointerType === "mouse" && e.button !== 0) {
                return;
            }
            // Don't hijack clicks on links inside SVGs
            if (e.target && e.target.closest && e.target.closest("a")) {
                return;
            }
            self.stage.setPointerCapture(e.pointerId);
            self.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
            if (self.pointers.size === 1) {
                self.stage.classList.add("is-dragging");
            } else if (self.pointers.size === 2) {
                var pts = Array.from(self.pointers.values());
                self.lastPinchDist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
                self.lastPinchMid = {
                    x: (pts[0].x + pts[1].x) / 2,
                    y: (pts[0].y + pts[1].y) / 2,
                };
            }
        };

        this._onPointerMove = function (e) {
            if (!self.pointers.has(e.pointerId)) {
                return;
            }
            var prev = self.pointers.get(e.pointerId);
            self.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

            if (self.pointers.size === 1) {
                var dx = e.clientX - prev.x;
                var dy = e.clientY - prev.y;
                if (dx !== 0 || dy !== 0) {
                    self.panByPixels(dx, dy);
                }
            } else if (self.pointers.size === 2) {
                var pts = Array.from(self.pointers.values());
                var dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
                var mid = {
                    x: (pts[0].x + pts[1].x) / 2,
                    y: (pts[0].y + pts[1].y) / 2,
                };
                if (self.lastPinchMid) {
                    self.panByPixels(mid.x - self.lastPinchMid.x, mid.y - self.lastPinchMid.y);
                }
                if (self.lastPinchDist && self.lastPinchDist > 4 && dist > 4) {
                    self.zoomAt(dist / self.lastPinchDist, mid.x, mid.y);
                }
                self.lastPinchDist = dist;
                self.lastPinchMid = mid;
            }
        };

        this._onPointerEnd = function (e) {
            self.pointers.delete(e.pointerId);
            if (self.pointers.size < 2) {
                self.lastPinchDist = null;
                self.lastPinchMid = null;
            }
            if (self.pointers.size === 0) {
                self.stage.classList.remove("is-dragging");
            }
        };

        this._onDblClick = function (e) {
            e.preventDefault();
            self.zoomAt(e.shiftKey ? 1 / 1.6 : 1.6, e.clientX, e.clientY);
        };

        this.stage.addEventListener("wheel", this._onWheel, { passive: false });
        this.stage.addEventListener("pointerdown", this._onPointerDown);
        this.stage.addEventListener("pointermove", this._onPointerMove);
        this.stage.addEventListener("pointerup", this._onPointerEnd);
        this.stage.addEventListener("pointercancel", this._onPointerEnd);
        this.stage.addEventListener("dblclick", this._onDblClick);

        if (typeof ResizeObserver !== "undefined") {
            this._resizeObserver = new ResizeObserver(function () {
                if (!self.destroyed) {
                    self.recomputeFit(false);
                }
            });
            this._resizeObserver.observe(this.stage);
        }
    };

    PanZoomController.prototype.destroy = function () {
        this.destroyed = true;
        this.stage.removeEventListener("wheel", this._onWheel);
        this.stage.removeEventListener("pointerdown", this._onPointerDown);
        this.stage.removeEventListener("pointermove", this._onPointerMove);
        this.stage.removeEventListener("pointerup", this._onPointerEnd);
        this.stage.removeEventListener("pointercancel", this._onPointerEnd);
        this.stage.removeEventListener("dblclick", this._onDblClick);
        if (this._resizeObserver) {
            this._resizeObserver.disconnect();
        }
    };

    // --- Shared Fullscreen Modal ---
    var modalState = {
        root: null,
        titleEl: null,
        zoomLabel: null,
        stage: null,
        controller: null,
        openerBtn: null,
        savedOverflow: "",
    };

    function closeFullscreenModal() {
        if (!modalState.root || !modalState.root.classList.contains("is-open")) {
            return;
        }
        modalState.root.classList.remove("is-open");
        if (modalState.controller) {
            modalState.controller.destroy();
            modalState.controller = null;
        }
        modalState.stage.innerHTML = "";
        document.body.style.overflow = modalState.savedOverflow;
        if (modalState.openerBtn && typeof modalState.openerBtn.focus === "function") {
            modalState.openerBtn.focus();
        }
        modalState.openerBtn = null;
    }

    function ensureFullscreenModal() {
        if (modalState.root) {
            return;
        }

        var root = document.createElement("div");
        root.className = "ingrid-mermaid-modal";
        root.setAttribute("role", "dialog");
        root.setAttribute("aria-modal", "true");
        root.setAttribute("aria-label", "Interactive diagram viewer");
        root.innerHTML =
            '<div class="ingrid-mermaid-modal-bar">' +
            '  <div class="ingrid-mermaid-modal-meta">' +
            '    <span class="ingrid-mermaid-modal-title"></span>' +
            '    <span class="ingrid-mermaid-modal-hint">Scroll to zoom · Drag to pan · 0 Fit · 1 Actual size · Esc Close</span>' +
            "  </div>" +
            '  <div class="ingrid-mermaid-controls">' +
            '    <button type="button" class="ingrid-mermaid-btn" data-action="zoom-out" title="Zoom out (-)" aria-label="Zoom out">&minus;</button>' +
            '    <button type="button" class="ingrid-mermaid-btn ingrid-mermaid-zoom-readout" data-action="fit" title="Reset to fit (0)">100%</button>' +
            '    <button type="button" class="ingrid-mermaid-btn" data-action="zoom-in" title="Zoom in (+)" aria-label="Zoom in">+</button>' +
            '    <button type="button" class="ingrid-mermaid-btn" data-action="actual" title="Actual 1:1 text scale (1)">1:1</button>' +
            '    <button type="button" class="ingrid-mermaid-btn ingrid-mermaid-btn-close" data-action="close" title="Close fullscreen (Esc)" aria-label="Close fullscreen">&times; Close</button>' +
            "  </div>" +
            "</div>" +
            '<div class="ingrid-mermaid-stage"></div>';

        document.body.appendChild(root);

        modalState.root = root;
        modalState.titleEl = root.querySelector(".ingrid-mermaid-modal-title");
        modalState.zoomLabel = root.querySelector('[data-action="fit"]');
        modalState.stage = root.querySelector(".ingrid-mermaid-stage");

        root.querySelector('[data-action="zoom-in"]').addEventListener("click", function () {
            if (modalState.controller) modalState.controller.zoomAt(1.3);
        });
        root.querySelector('[data-action="zoom-out"]').addEventListener("click", function () {
            if (modalState.controller) modalState.controller.zoomAt(1 / 1.3);
        });
        root.querySelector('[data-action="fit"]').addEventListener("click", function () {
            if (modalState.controller) modalState.controller.reset();
        });
        root.querySelector('[data-action="actual"]').addEventListener("click", function () {
            if (modalState.controller) modalState.controller.setActualSize();
        });
        root.querySelector('[data-action="close"]').addEventListener("click", closeFullscreenModal);

        document.addEventListener("keydown", function (e) {
            if (!modalState.root || !modalState.root.classList.contains("is-open")) {
                return;
            }
            if (e.key === "Escape") {
                e.preventDefault();
                closeFullscreenModal();
            } else if (e.key === "+" || e.key === "=") {
                e.preventDefault();
                if (modalState.controller) modalState.controller.zoomAt(1.25);
            } else if (e.key === "-" || e.key === "_") {
                e.preventDefault();
                if (modalState.controller) modalState.controller.zoomAt(1 / 1.25);
            } else if (e.key === "0") {
                e.preventDefault();
                if (modalState.controller) modalState.controller.reset();
            } else if (e.key === "1") {
                e.preventDefault();
                if (modalState.controller) modalState.controller.setActualSize();
            } else if (e.key === "ArrowLeft") {
                e.preventDefault();
                if (modalState.controller) modalState.controller.panByPixels(80, 0);
            } else if (e.key === "ArrowRight") {
                e.preventDefault();
                if (modalState.controller) modalState.controller.panByPixels(-80, 0);
            } else if (e.key === "ArrowUp") {
                e.preventDefault();
                if (modalState.controller) modalState.controller.panByPixels(0, 80);
            } else if (e.key === "ArrowDown") {
                e.preventDefault();
                if (modalState.controller) modalState.controller.panByPixels(0, -80);
            }
        });
    }

    function openFullscreenModal(pristineSvg, origViewBox, title, openerBtn) {
        ensureFullscreenModal();
        if (modalState.controller) {
            modalState.controller.destroy();
            modalState.controller = null;
        }
        modalState.openerBtn = openerBtn || null;
        modalState.titleEl.textContent = title || "Diagram";
        modalState.stage.innerHTML = "";

        var clonedSvg = cloneSvgWithUniqueIds(pristineSvg, "-fs");
        modalState.stage.appendChild(clonedSvg);

        modalState.savedOverflow = document.body.style.overflow;
        document.body.style.overflow = "hidden";
        modalState.root.classList.add("is-open");

        // Initialize PanZoomController on the next frame once modal layout settles
        requestAnimationFrame(function () {
            if (!modalState.root.classList.contains("is-open")) {
                return;
            }
            modalState.controller = new PanZoomController(modalState.stage, clonedSvg, origViewBox, {
                pad: 1.08,
                maxInitialScale: 1.5,
                requireModifierForWheel: false,
                onChange: function (info) {
                    modalState.zoomLabel.textContent = Math.round(info.zoom * 100) + "%";
                },
            });
            var closeBtn = modalState.root.querySelector('[data-action="close"]');
            if (closeBtn) closeBtn.focus();
        });
    }

    // --- Upgrade each rendered <pre class="mermaid"> ---
    function findDirectSvg(pre) {
        if (!pre || !pre.children) {
            return null;
        }
        for (var i = 0; i < pre.children.length; i++) {
            var child = pre.children[i];
            if (child.tagName && child.tagName.toLowerCase() === "svg") {
                return child;
            }
        }
        return null;
    }

    function computeInlineHeight(viewport, orig) {
        var width = viewport.clientWidth || 860;
        var displayW = Math.min(width, orig.w);
        var naturalH = displayW * (orig.h / orig.w);
        // Add small breathing room; clamp so tiny diagrams look balanced and
        // very tall diagrams don't swallow multiple viewports.
        return Math.round(clamp(naturalH + 28, 220, 680));
    }

    function upgradeMermaidElement(pre) {
        if (!pre || pre.closest(".ingrid-mermaid-modal")) {
            return;
        }
        if (pre.getAttribute("data-processed") !== "true") {
            return;
        }
        // Only bind to the FINAL direct-child <svg> written by Mermaid after
        // render() finishes; ignore Mermaid's temporary scratch container
        // (<div id="dmermaid-N"><svg ...></div>) created mid-render.
        var svg = findDirectSvg(pre);
        if (!svg || svg.getAttribute("data-ingrid-bound") === "true") {
            return;
        }
        // Ensure Mermaid finished assigning a valid viewBox
        var vbRaw = svg.getAttribute("viewBox");
        if (!vbRaw) {
            return;
        }

        svg.setAttribute("data-ingrid-bound", "true");
        if (typeof pre._ingridCleanup === "function") {
            pre._ingridCleanup();
            pre._ingridCleanup = null;
        }

        var origViewBox = parseViewBox(svg);
        var pristineSvg = svg.cloneNode(true);
        pristineSvg.removeAttribute("data-ingrid-bound");
        var title = findDiagramTitle(pre);

        var card = pre.closest(".ingrid-mermaid-card");
        var toolbar;
        var viewport;
        if (!card) {
            card = document.createElement("div");
            card.className = "ingrid-mermaid-card";

            toolbar = document.createElement("div");
            toolbar.className = "ingrid-mermaid-toolbar";
            toolbar.innerHTML =
                '<span class="ingrid-mermaid-hint">Drag to pan · Ctrl+Scroll or +/- to zoom · Double-click to zoom</span>' +
                '<div class="ingrid-mermaid-controls">' +
                '  <button type="button" class="ingrid-mermaid-btn" data-action="zoom-out" title="Zoom out" aria-label="Zoom out">&minus;</button>' +
                '  <button type="button" class="ingrid-mermaid-btn ingrid-mermaid-zoom-readout" data-action="fit" title="Reset view">100%</button>' +
                '  <button type="button" class="ingrid-mermaid-btn" data-action="zoom-in" title="Zoom in" aria-label="Zoom in">+</button>' +
                '  <button type="button" class="ingrid-mermaid-btn" data-action="actual" title="Actual 1:1 text scale">1:1</button>' +
                '  <button type="button" class="ingrid-mermaid-btn ingrid-mermaid-btn-primary" data-action="fullscreen" title="Open interactive fullscreen viewer" aria-label="Open fullscreen">&#x26F6; Fullscreen</button>' +
                "</div>";

            viewport = document.createElement("div");
            viewport.className = "ingrid-mermaid-viewport";

            pre.parentNode.insertBefore(card, pre);
            card.appendChild(toolbar);
            card.appendChild(viewport);
            viewport.appendChild(pre);
        } else {
            toolbar = card.querySelector(".ingrid-mermaid-toolbar");
            viewport = card.querySelector(".ingrid-mermaid-viewport");
        }

        viewport.style.height = computeInlineHeight(viewport, origViewBox) + "px";

        var zoomReadout = toolbar.querySelector('[data-action="fit"]');
        var controller = new PanZoomController(viewport, svg, origViewBox, {
            pad: 1.06,
            maxInitialScale: 1.15,
            requireModifierForWheel: true,
            onChange: function (info) {
                zoomReadout.textContent = Math.round(info.zoom * 100) + "%";
            },
        });

        var onZoomIn = function () {
            controller.zoomAt(1.3);
        };
        var onZoomOut = function () {
            controller.zoomAt(1 / 1.3);
        };
        var onReset = function () {
            controller.reset();
        };
        var onActual = function () {
            controller.setActualSize();
        };
        var fsBtn = toolbar.querySelector('[data-action="fullscreen"]');
        var onFullscreen = function () {
            openFullscreenModal(pristineSvg, origViewBox, title, fsBtn);
        };

        var zoomInBtn = toolbar.querySelector('[data-action="zoom-in"]');
        var zoomOutBtn = toolbar.querySelector('[data-action="zoom-out"]');
        var actualBtn = toolbar.querySelector('[data-action="actual"]');

        zoomInBtn.addEventListener("click", onZoomIn);
        zoomOutBtn.addEventListener("click", onZoomOut);
        zoomReadout.addEventListener("click", onReset);
        actualBtn.addEventListener("click", onActual);
        fsBtn.addEventListener("click", onFullscreen);

        pre._ingridCleanup = function () {
            controller.destroy();
            zoomInBtn.removeEventListener("click", onZoomIn);
            zoomOutBtn.removeEventListener("click", onZoomOut);
            zoomReadout.removeEventListener("click", onReset);
            actualBtn.removeEventListener("click", onActual);
            fsBtn.removeEventListener("click", onFullscreen);
        };
    }

    var scanTimer = null;

    function scanAndUpgrade() {
        scanTimer = null;
        document.querySelectorAll("pre.mermaid").forEach(upgradeMermaidElement);
    }

    function scheduleScan() {
        if (scanTimer !== null) {
            return;
        }
        scanTimer = setTimeout(scanAndUpgrade, 30);
    }

    function startObserver() {
        scheduleScan();
        if (typeof MutationObserver === "undefined" || !document.body) {
            return;
        }
        var observer = new MutationObserver(function (mutations) {
            for (var i = 0; i < mutations.length; i++) {
                var target = mutations[i].target;
                if (target && target.nodeType === 1) {
                    if (
                        (target.matches && target.matches("pre.mermaid")) ||
                        (target.closest && target.closest("pre.mermaid"))
                    ) {
                        scheduleScan();
                        return;
                    }
                }
            }
        });
        observer.observe(document.body, {
            childList: true,
            subtree: true,
            attributes: true,
            attributeFilter: ["data-processed"],
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", startObserver);
    } else {
        startObserver();
    }
    window.addEventListener("load", function () {
        scheduleScan();
        setTimeout(scanAndUpgrade, 300);
        setTimeout(scanAndUpgrade, 1000);
    });
})();
