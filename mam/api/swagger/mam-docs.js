// Initialisation de Swagger UI pour l'API de Theia (fichier séparé : aucun script en ligne, CSP script-src 'self').
// - schéma : /openapi.json, généré depuis le code ;
// - persistAuthorization: false : le jeton saisi dans « Authorize » reste dans l'onglet, jamais dans le stockage du
//   navigateur ;
// - validatorUrl: null : aucun appel au validateur en ligne de swagger.io (aucune ressource externe).
(function () {
  var host = document.getElementById('swagger-ui');
  window.ui = SwaggerUIBundle({
    url: host.getAttribute('data-openapi-url'),
    dom_id: '#swagger-ui',
    deepLinking: true,
    persistAuthorization: false,
    tryItOutEnabled: false,
    displayRequestDuration: true,
    docExpansion: 'none',
    defaultModelsExpandDepth: 0,
    filter: true,
    validatorUrl: null,
    syntaxHighlight: { activated: true, theme: 'agate' },
  });
}());
