/*
 * Autosave for the hub's text editors: the LinkedIn post, the tweet, the essay, and the essay's argument (EXE-296).
 *
 * A form marked data-autosave="<key>" saves by itself. Its saved fields carry data-autosave-field. A field that
 * must not save empty carries data-autosave-required, and data-autosave-label names it in the status. A hidden
 * input marked data-autosave-extra travels with each save (the post's "base" text). The form's action, or
 * data-autosave-url, receives each save. A span with data-autosave-status shows "Saving…", "Saved", or the
 * problem in plain words.
 *
 * A save runs about a second after typing stops, when a field loses focus, and when the page hides (with
 * keepalive, so the browser finishes it). Saves for one editor run one at a time: when the text changes during
 * a save, the next save follows with the newest text.
 *
 * The server answers a save with a fragment, never with the editor. Each top-level element in the fragment
 * that has an id replaces the element on the page with that id. The editor is never replaced.
 *
 * The page's polling and the action buttons use the same state: a poll never replaces an editor that has focus or
 * holds unsaved text, and an action waits for a pending save and runs only after it succeeds.
 */
(function () {
    'use strict';
    if (window.CosimoAutosave) return;

    var DEBOUNCE_MS = 1000;
    var RETRY_MS = 4000;
    var states = new WeakMap();

    function editors() { return Array.prototype.slice.call(document.querySelectorAll('[data-autosave]')); }
    function fields(form) { return Array.prototype.slice.call(form.querySelectorAll('[data-autosave-field]')); }

    // The text as the server last stored it, for a form that is new on the page: each field's default value.
    function snapshot(form, defaults) {
        return JSON.stringify(fields(form).map(function (f) { return [f.name, defaults ? f.defaultValue : f.value]; }));
    }

    function stateOf(form) {
        var st = states.get(form);
        if (!st) {
            st = { form: form, saved: snapshot(form, true), timer: null, retry: null, inflight: false, promise: null, failed: false };
            states.set(form, st);
        }
        return st;
    }

    function dirty(st) { return snapshot(st.form) !== st.saved; }
    // Text the server doesn't have yet, or a save under way: an action waits for it.
    function pending(st) { return st.form.isConnected && (dirty(st) || st.inflight); }
    // A poll must not replace this editor: it has pending text or the person is in it.
    function protectedNow(st) {
        return pending(st) || fields(st.form).indexOf(document.activeElement) !== -1;
    }
    function allStates() { return editors().map(stateOf); }

    function setStatus(st, text, isError) {
        var out = st.form.querySelector('[data-autosave-status]');
        if (!out) return;
        out.textContent = text;
        out.classList.toggle('error', !!isError);
    }

    function emptyField(st) {
        var found = fields(st.form).filter(function (f) { return f.hasAttribute('data-autosave-required') && !f.value.trim(); })[0];
        return found ? (found.getAttribute('data-autosave-label') || 'text') : '';
    }

    function csrf() {
        var input = document.querySelector('[name=csrfmiddlewaretoken]');
        return input ? input.value : '';
    }

    // Put the answer's pieces on the page by id. The editor is never among them.
    function apply(html) {
        var box = document.createElement('template');
        box.innerHTML = html;
        Array.prototype.slice.call(box.content.children).forEach(function (node) {
            if (!node.id) return;
            var old = document.getElementById(node.id);
            if (!old) return;
            // Keep the version rows the person opened.
            old.querySelectorAll('details[open]').forEach(function (d) {
                var row = d.closest('[data-version]');
                var twin = row && node.querySelector('[data-version="' + row.getAttribute('data-version') + '"] details');
                if (twin) twin.setAttribute('open', '');
            });
            old.replaceWith(node);
            if (window.htmx) window.htmx.process(node);
        });
    }

    function send(st, keepalive) {
        var form = st.form;
        var params = new URLSearchParams();
        fields(form).forEach(function (f) { params.append(f.name, f.value); });
        form.querySelectorAll('[data-autosave-extra]').forEach(function (f) { params.append(f.name, f.value); });
        var url = form.getAttribute('data-autosave-url') || form.getAttribute('action');
        return fetch(url, {
            method: 'POST',
            credentials: 'same-origin',
            redirect: 'manual',
            keepalive: !!keepalive,
            headers: {
                'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
                'X-CSRFToken': csrf(),
                'X-Autosave': '1'
            },
            body: params.toString()
        });
    }

    // Saves the editor's present text. Resolves true when the server holds it, false when it doesn't.
    function save(st, keepalive) {
        clearTimeout(st.timer);
        clearTimeout(st.retry);
        if (!st.form.isConnected) return Promise.resolve(true);
        // A save is under way. Its answer starts the next one if the text changed meanwhile.
        if (st.inflight) return st.promise;
        var snap = snapshot(st.form);
        if (snap === st.saved) return Promise.resolve(true);
        var empty = emptyField(st);
        if (empty) {
            setStatus(st, 'The ' + empty + ' is empty, so it wasn’t saved.', false);
            return Promise.resolve(false);
        }
        st.inflight = true;
        setStatus(st, 'Saving…', false);
        st.promise = send(st, keepalive).then(function (response) {
            st.inflight = false;
            if (response.status === 200 && response.headers.get('X-Autosave') === 'saved') {
                return response.text().then(function (html) {
                    st.saved = snap;
                    st.failed = false;
                    st.form.querySelectorAll('[data-autosave-extra]').forEach(function (f) {
                        if (f.name === 'base') f.value = fields(st.form).filter(function (x) { return x.name === 'text'; }).map(function (x) { return x.value; })[0] || f.value;
                    });
                    apply(html);
                    setStatus(st, 'Saved', false);
                    return dirty(st) ? save(st) : true;
                });
            }
            if (response.type === 'opaqueredirect' || response.status === 0) {
                st.failed = true;
                setStatus(st, 'You’re signed out. Sign in again, then reload this page.', true);
                return false;
            }
            if (response.status >= 400 && response.status < 500) {
                var kind = response.headers.get('Content-Type') || '';
                return (kind.indexOf('text/plain') === 0 ? response.text() : Promise.resolve('')).then(function (message) {
                    st.failed = true;
                    setStatus(st, message || 'Couldn’t save. Reload the page, then try again.', true);
                    return false;
                });
            }
            return transient(st);
        }, function () {
            st.inflight = false;
            return transient(st);
        });
        return st.promise;
    }

    // The server or the network failed. Say so and try again in a few seconds.
    function transient(st) {
        st.failed = true;
        setStatus(st, 'Couldn’t save. Trying again.', true);
        st.retry = setTimeout(function () { save(st); }, RETRY_MS);
        return false;
    }

    function flush() {
        var open = allStates().filter(pending);
        if (!open.length) return Promise.resolve(true);
        return Promise.all(open.map(function (st) { return save(st); })).then(function (all) {
            return all.every(Boolean);
        });
    }

    function formOf(target) {
        var field = target.closest && target.closest('[data-autosave-field]');
        return field ? field.closest('[data-autosave]') : null;
    }

    document.addEventListener('input', function (e) {
        var form = formOf(e.target);
        if (!form) return;
        var st = stateOf(form);
        clearTimeout(st.timer);
        clearTimeout(st.retry);
        if (dirty(st)) setStatus(st, '', false);
        st.timer = setTimeout(function () { save(st); }, DEBOUNCE_MS);
    });

    document.addEventListener('focusout', function (e) {
        var form = formOf(e.target);
        if (form && dirty(stateOf(form))) save(stateOf(form));
    });

    // The page is going away or hidden: the browser finishes these requests after the page is gone.
    function leaving() {
        allStates().forEach(function (st) {
            if (dirty(st) && !st.inflight && !emptyField(st)) save(st, true);
        });
    }
    window.addEventListener('pagehide', leaving);
    document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'hidden') leaving(); });

    // The form never submits itself.
    document.addEventListener('submit', function (e) {
        var form = e.target;
        if (form.matches && form.matches('[data-autosave]')) { e.preventDefault(); return; }
        // A form that htmx sends is held by the htmx:confirm handler below.
        if (form.hasAttribute('hx-post') || form.hasAttribute('hx-get') || form.dataset.autosaveReleased) return;
        if (!allStates().some(pending)) return;
        e.preventDefault();
        e.stopImmediatePropagation();
        var submitter = e.submitter;
        flush().then(function (ok) {
            if (!ok) return;
            form.dataset.autosaveReleased = '1';
            try { form.requestSubmit(submitter || undefined); } finally { delete form.dataset.autosaveReleased; }
        });
    }, true);

    // An action that htmx sends (Schedule, Discard, Ask for a change) waits for the save, then runs on the newest text.
    document.body.addEventListener('htmx:confirm', function (e) {
        var d = e.detail;
        if (!d || !d.path || String(d.verb).toLowerCase() === 'get') return;
        if (d.elt && d.elt.hasAttribute && d.elt.hasAttribute('data-autosave')) return;
        if (!allStates().some(pending)) return;
        e.preventDefault();
        flush().then(function (ok) { if (ok) d.issueRequest(true); });
    });

    // A poll names the editors it must not replace.
    document.body.addEventListener('htmx:configRequest', function (e) {
        var elt = e.detail.elt;
        if (elt && elt.id === 'review-live' && allStates().some(protectedNow)) e.detail.parameters.editing = '1';
    });

    // A swap that would replace an editor holding the person's text keeps the person's text.
    function holdsProtected(node) {
        if (!node || !node.querySelectorAll) return false;
        var inside = node.matches && node.matches('[data-autosave]') ? [node] : [];
        return inside.concat(Array.prototype.slice.call(node.querySelectorAll('[data-autosave]'))).some(function (f) {
            return protectedNow(stateOf(f));
        });
    }
    document.body.addEventListener('htmx:oobBeforeSwap', function (e) {
        if (holdsProtected(e.detail.target)) e.preventDefault();
    });
    document.body.addEventListener('htmx:beforeSwap', function (e) {
        var cfg = e.detail.requestConfig;
        if (cfg && String(cfg.verb).toLowerCase() === 'get' && holdsProtected(e.detail.target)) e.detail.shouldSwap = false;
    });

    window.CosimoAutosave = { flush: flush };
})();
