#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>

#include "expat.h"

static void *expat_handle = NULL;

static void *load_sym(const char *name) {
  void *sym;
  if (expat_handle == NULL) {
    expat_handle = dlopen("libexpat.so.1", RTLD_NOW | RTLD_GLOBAL);
    if (expat_handle == NULL) {
      expat_handle = dlopen("libexpat.so", RTLD_NOW | RTLD_GLOBAL);
    }
    if (expat_handle == NULL) {
      fprintf(stderr, "expat_shim: cannot load libexpat.so.1 or libexpat.so: %s\n", dlerror());
      exit(EXIT_FAILURE);
    }
  }
  sym = dlsym(expat_handle, name);
  if (sym == NULL) {
    fprintf(stderr, "expat_shim: missing symbol %s in libexpat\n", name);
    exit(EXIT_FAILURE);
  }
  return sym;
}

XML_Parser XML_ParserCreate(const XML_Char *encoding) {
  typedef XML_Parser (*fn_t)(const XML_Char *);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_ParserCreate");
  return fn(encoding);
}

void XML_UseParserAsHandlerArg(XML_Parser parser) {
  typedef void (*fn_t)(XML_Parser);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_UseParserAsHandlerArg");
  fn(parser);
}

void XML_SetElementHandler(XML_Parser parser, XML_StartElementHandler start, XML_EndElementHandler end) {
  typedef void (*fn_t)(XML_Parser, XML_StartElementHandler, XML_EndElementHandler);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_SetElementHandler");
  fn(parser, start, end);
}

void XML_SetCharacterDataHandler(XML_Parser parser, XML_CharacterDataHandler handler) {
  typedef void (*fn_t)(XML_Parser, XML_CharacterDataHandler);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_SetCharacterDataHandler");
  fn(parser, handler);
}

void XML_SetUserData(XML_Parser parser, void *userData) {
  typedef void (*fn_t)(XML_Parser, void *);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_SetUserData");
  fn(parser, userData);
}

void *XML_GetBuffer(XML_Parser parser, int len) {
  typedef void *(*fn_t)(XML_Parser, int);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_GetBuffer");
  return fn(parser, len);
}

enum XML_Status XML_ParseBuffer(XML_Parser parser, int len, int isFinal) {
  typedef enum XML_Status (*fn_t)(XML_Parser, int, int);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_ParseBuffer");
  return fn(parser, len, isFinal);
}

enum XML_Status XML_Parse(XML_Parser parser, const char *s, int len, int isFinal) {
  typedef enum XML_Status (*fn_t)(XML_Parser, const char *, int, int);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_Parse");
  return fn(parser, s, len, isFinal);
}

XML_Size XML_GetCurrentLineNumber(XML_Parser parser) {
  typedef XML_Size (*fn_t)(XML_Parser);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_GetCurrentLineNumber");
  return fn(parser);
}

XML_Size XML_GetCurrentColumnNumber(XML_Parser parser) {
  typedef XML_Size (*fn_t)(XML_Parser);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_GetCurrentColumnNumber");
  return fn(parser);
}

enum XML_Error XML_GetErrorCode(XML_Parser parser) {
  typedef enum XML_Error (*fn_t)(XML_Parser);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_GetErrorCode");
  return fn(parser);
}

const XML_LChar *XML_ErrorString(enum XML_Error code) {
  typedef const XML_LChar *(*fn_t)(enum XML_Error);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_ErrorString");
  return fn(code);
}

void XML_ParserFree(XML_Parser parser) {
  typedef void (*fn_t)(XML_Parser);
  static fn_t fn = NULL;
  if (!fn) fn = (fn_t)load_sym("XML_ParserFree");
  fn(parser);
}
