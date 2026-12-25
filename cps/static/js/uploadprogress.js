/*
 * bootstrap-uploadprogress
 * github: https://github.com/jakobadam/bootstrap-uploadprogress
 *
 * Copyright (c) 2015 Jakob Aarøe Dam
 * Version 1.0.0
 * Licensed under the MIT license.
 */

(function($) {
    "use strict";

    $.support.xhrFileUpload = !!(window.FileReader && window.ProgressEvent);
    $.support.xhrFormData = !!window.FormData;

    if (!$.support.xhrFileUpload || !$.support.xhrFormData) {
        // skip decorating form
        return;
    }

    var template = "<div class=\"modal fade\" id=\"file-progress-modal\">" +
    "<div class=\"modal-dialog upload-modal-dialog\">" +
    "  <div class=\"modal-content\">" +
    "    <div class=\"modal-header\">" +
    "      <button type=\"button\" class=\"close\" data-dismiss=\"modal\" aria-label=\"Close\"><span aria-hidden=\"true\">&times;</span></button>" +
    "      <h4 class=\"modal-title\">Uploading</h4>" +
    "    </div>" +
    "    <div class=\"modal-body\">" +
    "      <div class=\"modal-message\"></div>" +
    "      <div class=\"progress\">" +
    "        <div class=\"progress-bar progress-bar-striped active\" role=\"progressbar\" aria-valuenow=\"0\" aria-valuemin=\"0\"" +
    "             aria-valuemax=\"100\" style=\"width: 0%;min-width: 2em;\">" +
    "          0%" +
    "        </div>" +
    "     </div>" +
    "   </div>" +
    "   <div class=\"modal-footer\" style=\"display:none\">" +
    "     <button type=\"button\" class=\"btn btn-default\" data-dismiss=\"modal\">Close</button>" +
    "   </div>" +
    "   </div>" +
    "  </div>" +
    "</div>";

    function generateUploadId() {
        var chars = "0123456789abcdef";
        var id = "";
        var i;
        if (window.crypto && window.crypto.getRandomValues) {
            var buf = new Uint8Array(16);
            window.crypto.getRandomValues(buf);
            for (i = 0; i < buf.length; i++) {
                id += ("0" + buf[i].toString(16)).slice(-2);
            }
            return id;
        }
        for (i = 0; i < 32; i++) {
            id += chars.charAt(Math.floor(Math.random() * chars.length));
        }
        return id;
    }

    var UploadProgress = function(element, options) {
        this.options = options;
        this.$element = $(element);
        this._cancelled = false;
    };

    UploadProgress.prototype = {

        constructor: function() {
            this.$form = this.$element;
            this.$form.on("submit", $.proxy(this.submit, this));
            this.$modal = $(this.options.template);
            this.$modalTitle = this.$modal.find(".modal-title");
            this.$modalMessage = this.$modal.find(".modal-message");
            this.$modalFooter = this.$modal.find(".modal-footer");
            this.$modalBar = this.$modal.find(".progress-bar");

            // Translate texts
            this.$modalTitle.text(this.options.modalTitle);
            this.$modalFooter.children("button").text(this.options.modalFooter);

            this.$modal.on("hidden.bs.modal", $.proxy(this.reset, this));
        },

        reset: function() {
            this._cancelled = true;
            this.$modalTitle.text(this.options.modalTitle);
            this.$modalMessage.text("");
            this.$modalFooter.hide();
            this.$modalBar.addClass("progress-bar-success");
            this.$modalBar.removeClass("progress-bar-danger");
            if (this.xhr) {
                this.xhr.abort();
            }
        },

        submit: function(e) {
            e.preventDefault();
            this._cancelled = false;
            this.$modalMessage.text("");
            this.$modalBar.removeClass("progress-bar-danger");

            this.$modal.modal({
                backdrop: "static",
                keyboard: false
            });

            if (this.$form.attr("id") === "form-upload") {
                var input = this.$form.find("#btn-upload")[0];
                if (input && input.files && input.files.length > 0) {
                    var zipFiles = [];
                    var otherFiles = [];
                    var i;
                    for (i = 0; i < input.files.length; i++) {
                        if (/\.zip$/i.test(input.files[i].name)) {
                            zipFiles.push(input.files[i]);
                        } else {
                            otherFiles.push(input.files[i]);
                        }
                    }
                    if (zipFiles.length > 0) {
                        this.uploadWithZips(otherFiles, zipFiles);
                        return;
                    }
                }
            }

            // We need the native XMLHttpRequest for the progress event
            var xhr = new XMLHttpRequest();
            this.xhr = xhr;

            xhr.addEventListener("load", $.proxy(this.success, this, xhr));
            xhr.addEventListener("error", $.proxy(this.error, this, xhr));

            xhr.upload.addEventListener("progress", $.proxy(this.progress, this));

            var form = this.$form;

            xhr.open(form.attr("method"), form.attr("action"));
            xhr.setRequestHeader("X-REQUESTED-WITH", "XMLHttpRequest");

            var data = new FormData(form.get(0));
            xhr.send(data);
        },

        uploadWithZips: function(otherFiles, zipFiles) {
            var self = this;
            var actionUrl = this.$form.attr("action");
            var csrfToken = this.$form.find("input[name='csrf_token']").val() || "";
            var zipIndex = 0;

            function startNextZip() {
                if (self._cancelled) {
                    return;
                }
                if (zipIndex >= zipFiles.length) {
                    self.setProgress(100);
                    window.location.href = self.options.redirect_url;
                    return;
                }
                var file = zipFiles[zipIndex];
                zipIndex += 1;
                self.uploadSingleZip(actionUrl, csrfToken, file, function(doneUrl) {
                    if (zipIndex >= zipFiles.length) {
                        self.setProgress(100);
                        window.location.href = doneUrl || self.options.redirect_url;
                    } else {
                        startNextZip();
                    }
                });
            }

            if (otherFiles.length > 0) {
                var fd = new FormData();
                var idx;
                fd.append("csrf_token", csrfToken);
                for (idx = 0; idx < otherFiles.length; idx++) {
                    fd.append("btn-upload", otherFiles[idx]);
                }
                var xhr = new XMLHttpRequest();
                this.xhr = xhr;
                this.$modalMessage.text("Subiendo libros individuales...");
                xhr.addEventListener("load", function() {
                    if (xhr.status === 0 || xhr.status >= 400) {
                        self.error(xhr);
                        return;
                    }
                    startNextZip();
                });
                xhr.addEventListener("error", function() {
                    self.error(xhr);
                });
                xhr.open("POST", actionUrl);
                xhr.setRequestHeader("X-REQUESTED-WITH", "XMLHttpRequest");
                xhr.send(fd);
            } else {
                startNextZip();
            }
        },

        uploadSingleZip: function(actionUrl, csrfToken, file, onComplete) {
            var self = this;
            var chunkSize = 5 * 1024 * 1024;
            var totalChunks = Math.max(1, Math.ceil(file.size / chunkSize));
            var uploadId = generateUploadId();

            function showChunkError(xhr) {
                if (self._cancelled) {
                    return;
                }
                var errMsg = "";
                try {
                    var parsed = $.parseJSON(xhr.responseText);
                    if (parsed && parsed.error) {
                        errMsg = parsed.error;
                    }
                } catch (ignore) {
                    errMsg = "";
                }
                self.$modalTitle.text(self.options.modalTitleFailed);
                self.$modalBar.removeClass("progress-bar-success");
                self.$modalBar.addClass("progress-bar-danger");
                self.$modalBar.attr("aria-valuenow", 100);
                self.$modalBar.css("width", "100%");
                self.$modalBar.text(errMsg || ("Error HTTP " + xhr.status));
                self.$modalFooter.show();
            }

            function processBatch() {
                if (self._cancelled) {
                    return;
                }
                var fd = new FormData();
                fd.append("csrf_token", csrfToken);
                fd.append("upload_id", uploadId);
                fd.append("filename", file.name);
                fd.append("batch_size", "10");

                var xhr = new XMLHttpRequest();
                self.xhr = xhr;
                xhr.addEventListener("load", function() {
                    if (self._cancelled) {
                        return;
                    }
                    if (xhr.status === 0 || xhr.status >= 400) {
                        showChunkError(xhr);
                        return;
                    }
                    var resp;
                    try {
                        resp = $.parseJSON(xhr.responseText);
                    } catch (ignore) {
                        showChunkError(xhr);
                        return;
                    }
                    var processed = resp.processed || 0;
                    var total = resp.total || 0;
                    var pct = total > 0 ? 50 + Math.round((processed / total) * 50) : 100;
                    self.$modalMessage.text("Importando " + file.name + " (" + processed + " / " + total + ")...");
                    self.setProgress(Math.min(pct, 100));
                    if (resp.status === "done") {
                        onComplete(resp.location);
                    } else {
                        processBatch();
                    }
                });
                xhr.addEventListener("error", function() {
                    showChunkError(xhr);
                });
                xhr.open("POST", actionUrl + "/process_zip");
                xhr.setRequestHeader("X-REQUESTED-WITH", "XMLHttpRequest");
                xhr.send(fd);
            }

            function sendChunk(chunkIndex) {
                if (self._cancelled) {
                    return;
                }
                var start = chunkIndex * chunkSize;
                var end = Math.min(file.size, start + chunkSize);
                var blob = file.slice(start, end);
                var fd = new FormData();
                fd.append("csrf_token", csrfToken);
                fd.append("upload_id", uploadId);
                fd.append("chunk_index", String(chunkIndex));
                fd.append("total_chunks", String(totalChunks));
                fd.append("filename", file.name);
                fd.append("chunk", blob, file.name + ".part" + chunkIndex);

                var xhr = new XMLHttpRequest();
                self.xhr = xhr;
                self.$modalMessage.text("Subiendo " + file.name + " (parte " + (chunkIndex + 1) + " / " + totalChunks + ")...");
                xhr.upload.addEventListener("progress", function(ev) {
                    if (ev.lengthComputable) {
                        var overall = (chunkIndex + (ev.loaded / ev.total)) / totalChunks;
                        self.setProgress(Math.round(overall * 50));
                    }
                });
                xhr.addEventListener("load", function() {
                    if (self._cancelled) {
                        return;
                    }
                    if (xhr.status === 0 || xhr.status >= 400) {
                        showChunkError(xhr);
                        return;
                    }
                    if (chunkIndex + 1 < totalChunks) {
                        sendChunk(chunkIndex + 1);
                    } else {
                        self.$modalMessage.text("Analizando " + file.name + "...");
                        self.setProgress(50);
                        processBatch();
                    }
                });
                xhr.addEventListener("error", function() {
                    showChunkError(xhr);
                });
                xhr.open("POST", actionUrl + "/chunk");
                xhr.setRequestHeader("X-REQUESTED-WITH", "XMLHttpRequest");
                xhr.send(fd);
            }

            sendChunk(0);
        },

        success: function(xhr) {
            if (xhr.status === 0 || xhr.status >= 400) {
                // HTTP 500 ends up here!?!
                return this.error(xhr);
            }
            this.setProgress(100);
            var url;
            var contentType = xhr.getResponseHeader("Content-Type");

            // make it possible to return the redirect URL in
            // a JSON response
            if (contentType.indexOf("application/json") !== -1) {
                var response = $.parseJSON(xhr.responseText);
                url = response.location;
            } else {
                url = this.options.redirect_url;
            }
            window.location.href = url;
        },

        // handle form error
        // we replace the form with the returned one
        error: function(xhr) {
            this.$modalTitle.text(this.options.modalTitleFailed);

            this.setProgress(100);
            this.$modalBar.removeClass("progress-bar-success");
            this.$modalBar.addClass("progress-bar-danger");
            this.$modalFooter.show();

            var contentType = xhr.getResponseHeader("Content-Type");
            // Write the error response to the document.
            if (xhr.status === 502 || xhr.status === 0) {
                if (xhr.statusText) {
                    this.$modalBar.text(xhr.statusText + ": File size may be too big");
                } else {
                    this.$modalBar.text("Error: File size may be too big");
                }

            }
            else if (contentType || xhr.status === 422) {
                var responseText = xhr.responseText;
                if (contentType.indexOf("text/plain") === -1) {
                    responseText = "<pre>" + responseText + "</pre>";
                    document.write(responseText);
                } else {
                    this.$modalBar.text(responseText);
                }
            } else {
                this.$modalBar.text(this.options.modalTitleFailed);
            }
        },

        setProgress: function(percent) {
            var txt = percent + "%";
            if (percent === 100) {
                txt = this.options.uploadedMsg;
            }
            this.$modalBar.attr("aria-valuenow", percent);
            this.$modalBar.text(txt);
            this.$modalBar.css("width", percent + "%");
        },

        progress: function(/*ProgressEvent*/e) {
            var percent = Math.round((e.loaded / e.total) * 100);
            this.setProgress(percent);
        },

        // replaceForm replaces the contents of the current form
        // with the form in the html argument.
        // We use the id of the current form to find the new form in the html
        replaceForm: function(html) {
            var newForm;
            var formId = this.$form.attr("id");
            if ( typeof formId !== "undefined") {
                newForm = $(html).find("#" + formId);
            } else {
                newForm = $(html).find("form");
            }
            // add the filestyle again
            newForm.find(":file").filestyle({buttonBefore: true});
            this.$form.html(newForm.children());
        }
    };

    $.fn.uploadprogress = function(options) {
        return this.each(function() {
            var _options = $.extend({}, $.fn.uploadprogress.defaults, options);
            var fileProgress = new UploadProgress(this, _options);
            fileProgress.constructor();
        });
    };

    $.fn.uploadprogress.defaults = {
        template: template,
        uploadedMsg: "Upload done, processing, please wait...",
        modalTitle: "Uploading",
        modalFooter: "Close",
        modalTitleFailed: "Upload failed"
        //redirect_url: ...
        // need to customize stuff? Add here, and change code accordingly.
    };

})(window.jQuery);
