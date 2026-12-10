
/* eslint-disable max-len */
// SPDX-FileCopyrightText: 2025 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
// SPDX-License-Identifier: AGPL-3.0-or-later

import React, { useMemo } from "react";
import { MetadataWidget } from "@ts4nfdi/terminology-service-suite";
import { useTssConfig } from "../hooks/useTssConfig";

export default function TssMetadata({
  iri,
  api,
  ontologyId,
  entityType = "class",
  parameter = "",
  useLegacy = false,
  tabs,
  onNavigateToDisambiguate,
  onNavigateToEntity,
  onNavigateToOntology,
}) {
  const { apiBase, ontology, lang } = useTssConfig();

  const resolvedApi = api ?? apiBase;
  const resolvedOntologyId = ontologyId ?? ontology ?? "OEO";

  const mergedParameter = useMemo(() => {
    const parts = [];

    if (parameter) {
      parts.push(parameter.replace(/^&+/, ""));
    }

    if (lang) {
      parts.push(`lang=${encodeURIComponent(lang)}`);
    }

    return parts.join("&");
  }, [parameter, lang]);

  const finalTabs = {
    altNamesTab: true,
    crossRefTab: true,
    graphViewTab: true,
    hierarchyTab: true,
    termDepictionTab: true,
    terminologyInfoTab: true,
    ...(tabs
      ? {
        altNamesTab: tabs.altNames ?? true,
        crossRefTab: tabs.crossRef ?? true,
        graphViewTab: tabs.graphView ?? true,
        hierarchyTab: tabs.hierarchy ?? true,
        termDepictionTab: tabs.termDepiction ?? true,
        terminologyInfoTab: tabs.terminologyInfo ?? true,
      }
      : null),
  };

  const callbackProps = {
    ...(onNavigateToDisambiguate
      ? { onNavigateToDisambiguate }
      : {}),
    ...(onNavigateToEntity
      ? { onNavigateToEntity }
      : {}),
    ...(onNavigateToOntology
      ? { onNavigateToOntology }
      : {}),
  };

  if (!iri) return null;

  return (
  <MetadataWidget
    key ={iri}
    api={resolvedApi}
    ontologyId={resolvedOntologyId}
    entityType={entityType}
    iri={iri}
    parameter={mergedParameter}
    termLink=""
    initialSelectedTab="graphview"
    enableComparisonMode={true}
    rootWalk={true}
    {...finalTabs}
    {...callbackProps}
  />
);
}
