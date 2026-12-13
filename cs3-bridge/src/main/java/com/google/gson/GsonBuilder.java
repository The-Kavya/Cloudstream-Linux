package com.google.gson;

import java.lang.reflect.Type;

public class GsonBuilder {
    private boolean pretty = false;

    public GsonBuilder setPrettyPrinting() { this.pretty = true; return this; }
    public GsonBuilder disableHtmlEscaping() { return this; }
    public GsonBuilder serializeNulls() { return this; }
    public GsonBuilder setLenient() { return this; }
    public GsonBuilder excludeFieldsWithoutExposeAnnotation() { return this; }
    public GsonBuilder setFieldNamingPolicy(FieldNamingPolicy policy) { return this; }
    public GsonBuilder registerTypeAdapter(Type type, Object typeAdapter) { return this; }
    public Gson create() { return new Gson(pretty); }
}
