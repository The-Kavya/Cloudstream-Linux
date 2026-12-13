package android.content.res;

import java.io.ByteArrayInputStream;
import java.io.InputStream;

public class Resources {
    public String getString(int id) { return ""; }
    public InputStream openRawResource(int id) { return new ByteArrayInputStream(new byte[0]); }
}
