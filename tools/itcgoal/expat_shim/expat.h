#ifndef EXPAT_SHIM_H
#define EXPAT_SHIM_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef char XML_Char;
typedef char XML_LChar;
typedef unsigned long XML_Size;
typedef unsigned long XML_Index;
typedef struct XML_ParserStruct *XML_Parser;

enum XML_Status {
  XML_STATUS_ERROR = 0,
  XML_STATUS_OK = 1,
  XML_STATUS_SUSPENDED = 2
};

enum XML_Error {
  XML_ERROR_NONE = 0
};

typedef void (*XML_StartElementHandler)(void *userData, const XML_Char *name, const XML_Char **atts);
typedef void (*XML_EndElementHandler)(void *userData, const XML_Char *name);
typedef void (*XML_CharacterDataHandler)(void *userData, const XML_Char *s, int len);

#define XML_GetUserData(parser) (*(void **)(parser))

XML_Parser XML_ParserCreate(const XML_Char *encoding);
void XML_UseParserAsHandlerArg(XML_Parser parser);
void XML_SetElementHandler(XML_Parser parser, XML_StartElementHandler start, XML_EndElementHandler end);
void XML_SetCharacterDataHandler(XML_Parser parser, XML_CharacterDataHandler handler);
void XML_SetUserData(XML_Parser parser, void *userData);
void *XML_GetBuffer(XML_Parser parser, int len);
enum XML_Status XML_ParseBuffer(XML_Parser parser, int len, int isFinal);
enum XML_Status XML_Parse(XML_Parser parser, const char *s, int len, int isFinal);
XML_Size XML_GetCurrentLineNumber(XML_Parser parser);
XML_Size XML_GetCurrentColumnNumber(XML_Parser parser);
enum XML_Error XML_GetErrorCode(XML_Parser parser);
const XML_LChar *XML_ErrorString(enum XML_Error code);
void XML_ParserFree(XML_Parser parser);

#ifdef __cplusplus
}
#endif

#endif
