package android.webkit;

import android.content.Context;
import java.util.Map;

public class WebView {
    public WebView(Context context) {}
    public WebSettings getSettings() { return new WebSettings(); }
    public void setWebViewClient(WebViewClient client) {}
    public void loadUrl(String url) {}
    public void loadUrl(String url, Map<String, String> additionalHttpHeaders) {}
    public void evaluateJavascript(String script, ValueCallback<String> resultCallback) {}
    public void destroy() {}
}
