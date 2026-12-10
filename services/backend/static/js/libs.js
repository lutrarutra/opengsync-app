// Module-level cache
let _jspreadsheetLoadPromise = null;
let _univerLoadPromise = null;
let _plotlyLoadPromise = null;
let _interactjsLoadPromise = null;
let _sortablejsLoadPromise = null;

async function load_univer() {
    if (window.Univer && window.React && window.ECharts) {
        return;
    }

    if (_univerLoadPromise) {
        return _univerLoadPromise;
    }

    console.log("Loading Univer scripts and styles...");

    _univerLoadPromise = (async () => {
        const scripts = [
            'https://unpkg.com/react@18.3.1/umd/react.production.min.js',
            'https://unpkg.com/react-dom@18.3.1/umd/react-dom.production.min.js',
            'https://unpkg.com/rxjs@7.8.2/dist/bundles/rxjs.umd.min.js',
            'https://unpkg.com/echarts@5.6.0/dist/echarts.min.js',
            // Univer 1.x no longer ships UMD builds; stay on the last 0.x release
            'https://unpkg.com/@univerjs/presets@0.25.1/lib/umd/index.js',
            'https://unpkg.com/@univerjs/preset-sheets-core@0.25.1/lib/umd/index.js',
            'https://unpkg.com/@univerjs/preset-sheets-core@0.25.1/lib/umd/locales/en-US.js',
            'https://unpkg.com/@univerjs/preset-sheets-data-validation@0.25.1/lib/umd/index.js',
            'https://unpkg.com/@univerjs/preset-sheets-data-validation@0.25.1/lib/umd/locales/en-US.js'
        ];

        const styles = [
            'https://unpkg.com/@univerjs/preset-sheets-core@0.25.1/lib/index.css',
            'https://unpkg.com/@univerjs/preset-sheets-data-validation@0.25.1/lib/index.css'
        ];

        for (const src of scripts) {
            if (document.querySelector(`script[src="${src}"]`)) continue;
            
            await new Promise((resolve, reject) => {
                const script = document.createElement('script');
                script.src = src;
                script.async = true;
                script.onload = () => resolve();
                script.onerror = () => reject(new Error(`Failed to load: ${src}`));
                document.head.appendChild(script);
            });
        }

        const cssPromises = styles.map(href => {
            if (document.querySelector(`link[href="${href}"]`)) return Promise.resolve();
            return new Promise((resolve, reject) => {
                const link = document.createElement('link');
                link.rel = 'stylesheet';
                link.href = href;
                link.onload = resolve;
                link.onerror = () => reject(new Error(`Failed to load CSS: ${href}`));
                document.head.appendChild(link);
            });
        });
        await Promise.all(cssPromises);
    })();

    return _univerLoadPromise;
}


function load_plotly() {
    if (typeof Plotly !== 'undefined') {
        return Promise.resolve(Plotly);
    }

    if (_plotlyLoadPromise) {
        return _plotlyLoadPromise;
    }

    _plotlyLoadPromise = new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = "https://cdn.plot.ly/plotly-3.0.0.min.js";
        script.async = true;

        script.onload = () => {
            resolve(window.Plotly);
        };

        script.onerror = (err) => {
            _plotlyLoadPromise = null;
            reject(new Error('Failed to load Plotly script'));
        };

        document.head.appendChild(script);
    });

    return _plotlyLoadPromise;
}

function load_interactjs() {
    if (typeof interact !== 'undefined') {
        console.log("Interact.js is already loaded.");
        return Promise.resolve(interact);
    }
    if (_interactjsLoadPromise) {
        return _interactjsLoadPromise;
    }
    _interactjsLoadPromise = new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = "https://cdn.jsdelivr.net/npm/interactjs@1.10.28/dist/interact.min.js";
        script.async = true;
        script.onload = () => {
            resolve(window.interact);
        };
        script.onerror = (err) => {
            _interactjsLoadPromise = null;
            reject(new Error('Failed to load interact.js script'));
        };
        document.head.appendChild(script);
    });
    console.log("Loading interact.js script...");
    return _interactjsLoadPromise;
}

// SortableJS (MIT): drag and drop between lists, used by the planning board
function load_sortablejs() {
    if (typeof Sortable !== 'undefined') {
        return Promise.resolve(Sortable);
    }
    if (_sortablejsLoadPromise) {
        return _sortablejsLoadPromise;
    }
    _sortablejsLoadPromise = new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = "https://cdn.jsdelivr.net/npm/sortablejs@1.15.6/Sortable.min.js";
        script.async = true;
        script.onload = () => resolve(window.Sortable);
        script.onerror = () => {
            _sortablejsLoadPromise = null;
            reject(new Error('Failed to load SortableJS script'));
        };
        document.head.appendChild(script);
    });
    return _sortablejsLoadPromise;
}

async function load_jspreadsheet(jssExtendedUrl = '/static/js/jss-extended.js') {
    console.log(jssExtendedUrl);
    if (window.jspreadsheet && window.jSuites) {
        return;
    }
    if (_jspreadsheetLoadPromise) {
        return _jspreadsheetLoadPromise;
    }
    console.log("Loading JSpreadsheet scripts and styles...");
    _jspreadsheetLoadPromise = (async () => {
        const scripts = [
            'https://cdn.jsdelivr.net/npm/jsuites@6.5.0/dist/jsuites.min.js',
            jssExtendedUrl
        ];
        for (const src of scripts) {
            if (document.querySelector(`script[src="${src}"]`)) continue;
            await new Promise((resolve, reject) => {
                const script = document.createElement('script');
                script.src = src;
                script.async = false;
                script.onload = resolve;
                script.onerror = () => reject(new Error(`Failed to load: ${src}`));
                document.head.appendChild(script);
            });
        }

        // jspreadsheet's own stylesheets are compiled into style.css (style/vendor/jspreadsheet)
        const styles = [
            'https://cdn.jsdelivr.net/npm/jsuites@6.5.0/dist/jsuites.min.css'
        ];
        const cssPromises = styles.map(href => {
            if (document.querySelector(`link[href="${href}"]`)) return Promise.resolve();
            return new Promise((resolve, reject) => {
                const link = document.createElement('link');
                link.rel = 'stylesheet';
                link.href = href;
                link.type = 'text/css';
                link.onload = resolve;
                link.onerror = () => reject(new Error(`Failed to load CSS: ${href}`));
                document.head.appendChild(link);
            });
        });
        await Promise.all(cssPromises);
    })();
    return _jspreadsheetLoadPromise;
}