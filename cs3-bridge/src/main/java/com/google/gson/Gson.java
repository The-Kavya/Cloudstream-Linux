package com.google.gson;

import com.fasterxml.jackson.annotation.JsonAutoDetect;
import com.fasterxml.jackson.annotation.PropertyAccessor;
import com.fasterxml.jackson.databind.BeanDescription;
import com.fasterxml.jackson.databind.DeserializationConfig;
import com.fasterxml.jackson.databind.DeserializationContext;
import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.databind.JavaType;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.PropertyName;
import com.fasterxml.jackson.databind.SerializationFeature;
import com.fasterxml.jackson.databind.deser.ValueInstantiator;
import com.fasterxml.jackson.databind.deser.ValueInstantiators;
import com.fasterxml.jackson.databind.introspect.Annotated;
import com.fasterxml.jackson.databind.introspect.JacksonAnnotationIntrospector;
import com.fasterxml.jackson.databind.module.SimpleModule;
import com.google.gson.annotations.SerializedName;
import sun.misc.Unsafe;

import java.io.Reader;
import java.lang.reflect.Field;
import java.lang.reflect.Type;

public class Gson {
    private static final Unsafe UNSAFE = initUnsafe();
    private final ObjectMapper mapper;

    private static Unsafe initUnsafe() {
        try {
            Field f = Unsafe.class.getDeclaredField("theUnsafe");
            f.setAccessible(true);
            return (Unsafe) f.get(null);
        } catch (Throwable t) {
            return null;
        }
    }

    public Gson() {
        this(false);
    }

    Gson(boolean pretty) {
        this.mapper = new ObjectMapper();
        this.mapper.disable(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES);
        this.mapper.disable(SerializationFeature.FAIL_ON_EMPTY_BEANS);
        if (pretty) this.mapper.enable(SerializationFeature.INDENT_OUTPUT);
        this.mapper.setVisibility(PropertyAccessor.ALL, JsonAutoDetect.Visibility.NONE);
        this.mapper.setVisibility(PropertyAccessor.FIELD, JsonAutoDetect.Visibility.ANY);
        this.mapper.setAnnotationIntrospector(new JacksonAnnotationIntrospector() {
            @Override
            public PropertyName findNameForDeserialization(Annotated a) {
                SerializedName sn = a != null ? a.getAnnotation(SerializedName.class) : null;
                if (sn != null) return PropertyName.construct(sn.value());
                return super.findNameForDeserialization(a);
            }

            @Override
            public PropertyName findNameForSerialization(Annotated a) {
                SerializedName sn = a != null ? a.getAnnotation(SerializedName.class) : null;
                if (sn != null) return PropertyName.construct(sn.value());
                return super.findNameForSerialization(a);
            }
        });
        this.mapper.registerModule(new SimpleModule() {
            @Override
            public void setupModule(SetupContext context) {
                super.setupModule(context);
                context.addValueInstantiators(new ValueInstantiators.Base() {
                    @Override
                    public ValueInstantiator findValueInstantiator(
                            DeserializationConfig config,
                            BeanDescription beanDesc,
                            ValueInstantiator defaultInstantiator
                    ) {
                        if (defaultInstantiator.canCreateUsingDefault()) return defaultInstantiator;
                        final Class<?> cls = beanDesc.getBeanClass();
                        return new ValueInstantiator.Base(cls) {
                            @Override
                            public boolean canCreateUsingDefault() { return true; }

                            @Override
                            public Object createUsingDefault(DeserializationContext ctxt) {
                                try {
                                    var c = cls.getDeclaredConstructor();
                                    c.setAccessible(true);
                                    return c.newInstance();
                                } catch (Throwable t) {
                                    if (UNSAFE != null) {
                                        try { return UNSAFE.allocateInstance(cls); } catch (Throwable ignored) {}
                                    }
                                    throw new RuntimeException(t);
                                }
                            }
                        };
                    }
                });
            }
        });
    }

    @SuppressWarnings("unchecked")
    public <T> T fromJson(String json, Class<T> classOfT) {
        if (json == null) return null;
        if (JsonElement.class.isAssignableFrom(classOfT)) {
            return (T) JsonParser.parseString(json);
        }
        try {
            return mapper.readValue(json, classOfT);
        } catch (Exception e) {
            throw new JsonSyntaxException(e);
        }
    }

    @SuppressWarnings("unchecked")
    public <T> T fromJson(String json, Type typeOfT) {
        if (json == null) return null;
        if (typeOfT instanceof Class<?> && JsonElement.class.isAssignableFrom((Class<?>) typeOfT)) {
            return (T) JsonParser.parseString(json);
        }
        try {
            JavaType jt = mapper.getTypeFactory().constructType(typeOfT);
            return mapper.readValue(json, jt);
        } catch (Exception e) {
            throw new JsonSyntaxException(e);
        }
    }

    public <T> T fromJson(JsonElement json, Class<T> classOfT) {
        if (json == null || json.isJsonNull()) return null;
        return fromJson(json.toString(), classOfT);
    }

    public <T> T fromJson(JsonElement json, Type typeOfT) {
        if (json == null || json.isJsonNull()) return null;
        return fromJson(json.toString(), typeOfT);
    }

    public <T> T fromJson(Reader reader, Class<T> classOfT) {
        try {
            return mapper.readValue(reader, classOfT);
        } catch (Exception e) {
            throw new JsonIOException(e);
        }
    }

    public <T> T fromJson(Reader reader, Type typeOfT) {
        try {
            JavaType jt = mapper.getTypeFactory().constructType(typeOfT);
            return mapper.readValue(reader, jt);
        } catch (Exception e) {
            throw new JsonIOException(e);
        }
    }

    public String toJson(Object src) {
        if (src == null) return "null";
        if (src instanceof JsonElement) return src.toString();
        try {
            return mapper.writeValueAsString(src);
        } catch (Exception e) {
            throw new JsonIOException(e);
        }
    }

    public String toJson(Object src, Type typeOfSrc) {
        return toJson(src);
    }

    public JsonElement toJsonTree(Object src) {
        if (src == null) return JsonNull.INSTANCE;
        if (src instanceof JsonElement) return (JsonElement) src;
        try {
            JsonNode node = mapper.valueToTree(src);
            return JsonParser.fromJackson(node);
        } catch (Exception e) {
            throw new JsonIOException(e);
        }
    }
}
