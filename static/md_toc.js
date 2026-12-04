// Progressive enhancement for the markdown top-bar contents dropdown.
// The dropdown is a plain <details> and works without this script; this
// only closes it after picking a heading, tapping outside, or pressing Escape.
(function () {
    var toc = document.querySelector(".md-toc-bar");
    if (!toc) {
        return;
    }

    function close() {
        toc.open = false;
    }

    toc.addEventListener("click", function (event) {
        if (event.target.closest(".md-toc-dropdown a")) {
            close();
        }
    });

    // Capture phase, so a tap outside only dismisses the dropdown and never
    // also activates whatever link or button sits underneath it.
    document.addEventListener("click", function (event) {
        if (toc.open && !toc.contains(event.target)) {
            event.preventDefault();
            event.stopPropagation();
            close();
        }
    }, true);

    document.addEventListener("keydown", function (event) {
        if (event.key === "Escape" && toc.open) {
            close();
            toc.querySelector("summary").focus();
        }
    });
})();
