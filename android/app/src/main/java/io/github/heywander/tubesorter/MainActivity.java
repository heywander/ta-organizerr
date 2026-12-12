package io.github.heywander.tubesorter;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.webkit.CookieManager;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.SslErrorHandler;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

/**
 * Shows TubeSorter's own pages, loaded from the server the person chose.
 *
 * <p>The app holds no screens of its own beyond the server setup and the
 * "cannot be reached" message. Everything else is the server's page, so a
 * feature added to TubeSorter is in the app as soon as the server has it.
 * Only pages of that one server are shown here; any other link opens in the
 * phone's browser.
 */
public class MainActivity extends Activity {

    static final String EXTRA_SERVER_CHANGED = "server_changed";

    /** Links the pages use to ask the app for something. */
    private static final String APP_SCHEME = "tubesorter-app";
    private static final String STATE_SERVER = "server";

    private WebView web;
    private ProgressBar progress;
    private View error;
    private TextView errorMessage;
    private FrameLayout fullscreen;

    private String server;
    private String failedUrl;
    private boolean loadFailed;
    private boolean forgetHistory;

    private final Chrome chrome = new Chrome();

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        server = Prefs.server(this);
        if (server == null) {
            startActivity(new Intent(this, SetupActivity.class));
            finish();
            return;
        }

        setContentView(R.layout.activity_main);
        Insets.keepClear(findViewById(R.id.root));
        web = findViewById(R.id.web);
        progress = findViewById(R.id.progress);
        error = findViewById(R.id.error);
        errorMessage = findViewById(R.id.error_message);
        fullscreen = findViewById(R.id.fullscreen);
        findViewById(R.id.error_retry).setOnClickListener(view -> retry());
        findViewById(R.id.error_change).setOnClickListener(view -> changeServer());

        // A debug build can be inspected from a computer (chrome://inspect).
        // A release build cannot.
        WebView.setWebContentsDebuggingEnabled(
                (getApplicationInfo().flags & ApplicationInfo.FLAG_DEBUGGABLE) != 0);
        setUpWebView();

        boolean restored = savedInstanceState != null
                && server.equals(savedInstanceState.getString(STATE_SERVER))
                && web.restoreState(savedInstanceState) != null;
        if (!restored) {
            web.loadUrl(server + "/");
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (web == null || !intent.getBooleanExtra(EXTRA_SERVER_CHANGED, false)) {
            return;
        }
        String chosen = Prefs.server(this);
        if (chosen == null) {
            return;
        }
        server = chosen;
        forgetHistory = true;
        web.loadUrl(server + "/");
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void setUpWebView() {
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setSupportMultipleWindows(false);
        settings.setBuiltInZoomControls(false);
        settings.setDisplayZoomControls(false);
        // The pages look for this to show what only makes sense in the app.
        settings.setUserAgentString(settings.getUserAgentString() + " TubeSorterApp/" + versionName());

        CookieManager cookies = CookieManager.getInstance();
        cookies.setAcceptCookie(true);
        cookies.setAcceptThirdPartyCookies(web, false);

        web.setBackgroundColor(getColor(R.color.page));
        web.setWebViewClient(new Client());
        web.setWebChromeClient(chrome);
    }

    private String versionName() {
        try {
            return getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (PackageManager.NameNotFoundException impossible) {
            return "0";
        }
    }

    // ------------------------------------------------------------------ pages

    private final class Client extends WebViewClient {

        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri uri = request.getUrl();
            if (APP_SCHEME.equals(uri.getScheme())) {
                if ("change-server".equals(uri.getHost())) {
                    changeServer();
                }
                return true;
            }
            if (ServerAddress.sameOrigin(server, uri.toString())) {
                return false;
            }
            if (request.isForMainFrame()) {
                openOutside(uri);
            }
            return true;
        }

        @Override
        public void onPageStarted(WebView view, String url, Bitmap favicon) {
            loadFailed = false;
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError problem) {
            if (request.isForMainFrame()) {
                failedUrl = request.getUrl().toString();
                showError(getString(R.string.error_unreachable, shown(server)));
            }
        }

        @Override
        public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError problem) {
            // Never continue past a certificate that cannot be trusted.
            handler.cancel();
            String current = view.getUrl();
            if (current == null || problem.getUrl().equals(current) || error.getVisibility() == View.VISIBLE) {
                failedUrl = problem.getUrl();
                showError(getString(R.string.error_certificate, shown(server)));
            }
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            CookieManager.getInstance().flush();
            if (forgetHistory) {
                forgetHistory = false;
                view.clearHistory();
            }
            if (!loadFailed) {
                showPage();
            }
        }

        @Override
        public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
            // The page's process was killed, usually to free memory. The view
            // cannot be reused; start the screen again.
            if (view == web) {
                ((ViewGroup) web.getParent()).removeView(web);
                web.destroy();
                web = null;
                recreate();
            }
            return true;
        }
    }

    private final class Chrome extends WebChromeClient {

        private View shown;
        private CustomViewCallback done;

        boolean showingVideo() {
            return shown != null;
        }

        @Override
        public void onProgressChanged(WebView view, int percent) {
            progress.setProgress(percent);
            progress.setVisibility(percent < 100 ? View.VISIBLE : View.GONE);
        }

        @Override
        public void onShowCustomView(View view, CustomViewCallback callback) {
            if (shown != null) {
                callback.onCustomViewHidden();
                return;
            }
            shown = view;
            done = callback;
            fullscreen.addView(view, new FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
            fullscreen.setVisibility(View.VISIBLE);
            setSystemBarsHidden(true);
        }

        @Override
        public void onHideCustomView() {
            if (shown == null) {
                return;
            }
            fullscreen.removeView(shown);
            fullscreen.setVisibility(View.GONE);
            shown = null;
            setSystemBarsHidden(false);
            if (done != null) {
                done.onCustomViewHidden();
                done = null;
            }
        }
    }

    private void showPage() {
        error.setVisibility(View.GONE);
        web.setVisibility(View.VISIBLE);
    }

    private void showError(String message) {
        loadFailed = true;
        errorMessage.setText(message);
        web.setVisibility(View.INVISIBLE);
        error.setVisibility(View.VISIBLE);
    }

    private void retry() {
        if (web == null) {
            return;
        }
        loadFailed = false;
        web.loadUrl(failedUrl != null && ServerAddress.sameOrigin(server, failedUrl) ? failedUrl : server + "/");
    }

    private void changeServer() {
        startActivity(new Intent(this, SetupActivity.class));
    }

    /** Hands a link that is not the server's to whatever app opens such links. */
    private void openOutside(Uri uri) {
        String scheme = uri.getScheme();
        if (!"http".equals(scheme) && !"https".equals(scheme) && !"mailto".equals(scheme)) {
            return;
        }
        Intent open = new Intent(Intent.ACTION_VIEW, uri);
        open.addCategory(Intent.CATEGORY_BROWSABLE);
        try {
            startActivity(open);
        } catch (ActivityNotFoundException nothing) {
            Toast.makeText(this, R.string.error_no_browser, Toast.LENGTH_LONG).show();
        }
    }

    private static String shown(String origin) {
        return origin.replaceFirst("^https?://", "");
    }

    @SuppressWarnings("deprecation")
    private void setSystemBarsHidden(boolean hidden) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            WindowInsetsController bars = getWindow().getInsetsController();
            if (bars == null) {
                return;
            }
            if (hidden) {
                bars.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                bars.hide(WindowInsets.Type.systemBars());
            } else {
                bars.show(WindowInsets.Type.systemBars());
            }
        } else {
            getWindow().getDecorView().setSystemUiVisibility(hidden
                    ? View.SYSTEM_UI_FLAG_FULLSCREEN
                            | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                    : View.SYSTEM_UI_FLAG_VISIBLE);
        }
    }

    // -------------------------------------------------------------- lifecycle

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        if (chrome.showingVideo()) {
            chrome.onHideCustomView();
        } else if (web != null && error.getVisibility() != View.VISIBLE && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (web == null) {
            return;
        }
        web.onResume();
        // Coming back to the app is the usual moment the network has returned.
        if (error.getVisibility() == View.VISIBLE) {
            retry();
        }
    }

    @Override
    protected void onPause() {
        if (web != null) {
            web.onPause();
            CookieManager.getInstance().flush();
        }
        super.onPause();
    }

    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        if (web != null) {
            outState.putString(STATE_SERVER, server);
            web.saveState(outState);
        }
    }

    @Override
    protected void onDestroy() {
        if (web != null) {
            ViewGroup parent = (ViewGroup) web.getParent();
            if (parent != null) {
                parent.removeView(web);
            }
            web.destroy();
            web = null;
        }
        super.onDestroy();
    }
}
