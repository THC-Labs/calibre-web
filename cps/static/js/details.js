/* This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
 *    Copyright (C) 2018-2023 jkrehm, OzzieIsaacs
 *
 *  This program is free software: you can redistribute it and/or modify
 *  it under the terms of the GNU General Public License as published by
 *  the Free Software Foundation, either version 3 of the License, or
 *  (at your option) any later version.
 *
 *  This program is distributed in the hope that it will be useful,
 *  but WITHOUT ANY WARRANTY; without even the implied warranty of
 *  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 *  GNU General Public License for more details.
 *
 *  You should have received a copy of the GNU General Public License
 *  along with this program. If not, see <http://www.gnu.org/licenses/>.
 */

/* global _ */

function handleResponse (data) {
    $(".row-fluid.text-center").remove();
    $("#flash_danger").remove();
    $("#flash_success").remove();
    if (!jQuery.isEmptyObject(data)) {
        if($("#bookDetailsModal").is(":visible")) {
            data.forEach(function (item) {
                $(".modal-header").after('<div id="flash_' + item.type +
                    '" class="text-center alert alert-' + item.type + '">' + item.message + '</div>');
            });
        } else {
            data.forEach(function (item) {
                $(".navbar").after('<div class="row-fluid text-center">' +
                    '<div id="flash_' + item.type + '" class="alert alert-' + item.type + '">' + item.message + '</div>' +
                    '</div>');
            });
        }
    }
}
$(".sendbtn-form").click(function() {
    $.ajax({
        method: 'post',
        url: $(this).data('href'),
        data: {csrf_token: $("input[name='csrf_token']").val()},
        success: function (data) {
            handleResponse(data)
        }
    })
});

$(function() {
    $("#have_read_form").ajaxForm();
});

$("#have_read_cb").on("change", function() {
    $.ajax({
        url: this.closest("form").action,
        method:"post",
        data: $(this).closest("form").serialize(),
        error: function(response) {
            var data = [{type:"danger", message:response.responseText}]
            // $("#flash_success").parent().remove();
            $("#flash_danger").remove();
            $(".row-fluid.text-center").remove();
            if (!jQuery.isEmptyObject(data)) {
                $("#have_read_cb").prop("checked", !$("#have_read_cb").prop("checked"));
                if($("#bookDetailsModal").is(":visible")) {
                    data.forEach(function (item) {
                        $(".modal-header").after('<div id="flash_' + item.type +
                            '" class="text-center alert alert-' + item.type + '">' + item.message + '</div>');
                    });
                } else
                {
                    data.forEach(function (item) {
                        $(".navbar").after('<div class="row-fluid text-center" >' +
                            '<div id="flash_' + item.type + '" class="alert alert-' + item.type + '">' + item.message + '</div>' +
                            '</div>');
                    });
                }
            }
        }
    });
});

$(function() {
    $("#archived_form").ajaxForm();
});

$("#archived_cb").on("change", function() {
    $(this).closest("form").submit();
});

$(document).on("click", ".downloadBtn > #btnGroupDrop1", function (e) {
    var $button = $(this);
    var $group = $button.closest(".downloadBtn");
    var $menu = $group.children("ul.dropdown-menu");
    var isOpen = $button.attr("aria-expanded") === "true";

    e.preventDefault();
    e.stopPropagation();

    $(".downloadBtn.open").not($group).removeClass("open").children("ul.dropdown-menu").hide();
    $(".downloadBtn > #btnGroupDrop1").not($button).attr("aria-expanded", "false");

    if (isOpen) {
        $group.removeClass("open");
        $button.attr("aria-expanded", "false");
        $menu.hide();
    } else {
        $group.addClass("open");
        $button.attr("aria-expanded", "true");
        $menu.removeClass("offscreen");
        $menu.show();
    }
});

$(document).on("click", function (e) {
    if ($(e.target).closest(".downloadBtn").length === 0) {
        $(".downloadBtn.open").removeClass("open").children("ul.dropdown-menu").hide();
        $(".downloadBtn > #btnGroupDrop1").attr("aria-expanded", "false");
    }
});

(function() {
    var templates = {
        add: _.template(
            $("#template-shelf-add").html()
        ),
        remove: _.template(
            $("#template-shelf-remove").html()
        )
    };

    $("#add-to-shelves, #remove-from-shelves").on("click", "[data-shelf-action]", function (e) {
        e.preventDefault();
        $.ajax({
                url: $(this).data('href'),
                method:"post",
                data: {csrf_token:$("input[name='csrf_token']").val()},
            })
            .done(function() {
                var $this = $(this);
                switch ($this.data("shelf-action")) {
                    case "add":
                        $("#remove-from-shelves").append(
                            templates.remove({
                                add: $this.data('href'),
                                remove: $this.data("remove-href"),
                                content: $("<div>").text(this.textContent).html()
                            })
                        );
                        break;
                    case "remove":
                        $("#add-to-shelves").append(
                            templates.add({
                                add: $this.data("add-href"),
                                remove: $this.data('href'),
                                content: $("<div>").text(this.textContent).html(),
                            })
                        );
                        break;
                }
                this.parentNode.removeChild(this);
            }.bind(this))
            .fail(function(xhr) {
                var $msg = $("<span/>", { "class": "text-danger"}).text(xhr.responseText);
                $("#shelf-action-status").html($msg);

                setTimeout(function() {
                    $msg.remove();
                }, 10000);
            });
    });
})();

(function() {
    function renderStars($widget, stars) {
        $widget.find(".js-rate-star").each(function() {
            var $star = $(this);
            var val = parseInt($star.attr("data-stars"), 10);
            if (val <= stars) {
                $star.removeClass("glyphicon-star-empty").addClass("glyphicon-star good");
            } else {
                $star.removeClass("glyphicon-star good").addClass("glyphicon-star-empty");
            }
        });
    }

    function sendRating($widget, rating) {
        $.ajax({
            method: "POST",
            url: $widget.attr("data-rate-url"),
            data: {
                rating: rating,
                csrf_token: $widget.attr("data-csrf") || $("input[name='csrf_token']").val()
            },
            success: function(data) {
                if (!data || data.status !== "ok") {
                    return;
                }
                $widget.attr("data-display-stars", data.display_stars);
                $widget.attr("data-user-rating", data.user_rating);
                renderStars($widget, data.display_stars);
                var $clear = $widget.find(".js-rate-clear");
                var $summary = $widget.find(".js-rate-summary");
                if (data.user_rating > 0) {
                    $clear.show();
                } else {
                    $clear.hide();
                }
                if (data.rating_count > 0) {
                    var txt = data.avg_rating + " / 5 (" + data.rating_count + ")";
                    if (data.user_rating > 0) {
                        txt += " \u00b7 " + data.user_rating + "/5";
                    }
                    $summary.text(txt);
                } else {
                    $summary.text("");
                }
            }
        });
    }

    $(document).off(".rating");
    $(document).on("mouseenter.rating", ".single .js-book-rating .js-rate-star", function() {
        var $star = $(this);
        var $widget = $star.closest(".js-book-rating");
        renderStars($widget, parseInt($star.attr("data-stars"), 10));
    });
    $(document).on("mouseleave.rating", ".single .js-book-rating", function() {
        var $widget = $(this);
        renderStars($widget, parseInt($widget.attr("data-display-stars"), 10) || 0);
    });
    $(document).on("click.rating", ".single .js-book-rating .js-rate-star", function() {
        var $star = $(this);
        var $widget = $star.closest(".js-book-rating");
        sendRating($widget, parseInt($star.attr("data-stars"), 10));
    });
    $(document).on("click.rating", ".single .js-book-rating .js-rate-clear", function(e) {
        e.preventDefault();
        var $widget = $(this).closest(".js-book-rating");
        sendRating($widget, 0);
    });
})();

