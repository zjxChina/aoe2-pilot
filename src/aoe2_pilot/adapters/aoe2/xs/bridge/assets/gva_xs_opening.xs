// Shared opening listener for offline single-player maps and AI scripts.
const int openingMagic = 196837121;
const int openingEnd = 196837122;
const int townCenterObject = 109;
const int villagerObject = 83;
const int openingLumberCamp = 562;
const int openingMill = 68;
const int openingMiningCamp = 584;
const int openingGoldMine = 66;
const int openingStoneMine = 102;
const int openingHouse = 70;
const int openingBarracks = 12;
const int openingFarm = 50;
const int openingFeudalTech = 101;
const int openingCastleTech = 102;
const int openingLoom = 22;
const int openingWheelbarrow = 213;
const int openingHandCart = 249;
const int openingHorseCollar = 14;
const int openingHeavyPlow = 13;
const int openingCropRotation = 12;
const int openingDoubleBitAxe = 202;
const int openingBowSaw = 203;
const int openingTwoManSaw = 221;
const int openingGoldMining = 55;
const int openingGoldShaftMining = 182;
const int openingStoneMining = 278;
const int openingStoneShaftMining = 279;
const int openingMarket = 84;
const int openingBlacksmith = 103;
const int openingArcheryRange = 87;
const int openingStable = 101;
const int openingMilitia = 74;
const int openingSpearman = 93;
const int openingArcher = 4;
const int openingKnight = 38;
const int openingContinueBuild = 15;
const int openingContinueBuildReassign = 16;
const int openingQueueGather = 17;
const int openingSetRally = 18;
const int openingWorkerMove = 19;
const int openingWorkerReassignMove = 20;
const int openingWorkerStop = 21;
const int openingQueueMove = 22;
const int openingQueueBuild = 23;
const int openingTrackedView = -2;
const int openingMaxTrackedResources = 4096;
int openingToken = 0;
int openingSecond = 0;
int frameRows = 0;
int lastSequence = 0;
int lastVerb = 0;
int lastCode = 0;
int lastTarget = -1;
int lastFood = 0;
int lastGold = 0;
int lastWood = 0;
int lastStone = 0;
int lastCommandSecond = 0;
int wantedView = 0;
int reportedView = 0;
int viewTarget = -1;
int requested = -1;
int selected = -1;
int workerIds = -1;
int centerIds = -1;
int scoutIds = -1;
int currentScout = -1;
int nextScoutScan = 0;
int treeIds = -1;
int berryIds = -1;
int herds = -1;
int ownedHerds = -1;
int viewResources = -1;
int viewResourceCount = 0;
int prey = -1;
int predators = -1;
int goldMines = -1;
int stoneMines = -1;
int lumberCamps = -1;
int mills = -1;
int miningCamps = -1;
int houses = -1;
int knownFoundations = -1;
int knownFoundationCount = 0;
int barracks = -1;
int farms = -1;
int markets = -1;
int blacksmiths = -1;
int archeryRanges = -1;
int stables = -1;
int militaryIds = -1;
string openingCommandFile = "gva_xs_opening_command";
string openingViewFile = "gva_xs_opening_view";
int openingWritePlayer = -1;

bool openingOwnedVillager(int unit = -1) {
    return (xsDoesUnitExist(unit) && xsGetUnitOwner(unit) == 1 && xsGetUnitClass(unit) == cVillagerClass);
}

bool openingConstructing(int unit = -1) {
    return (xsGetUnitProperty(unit, cUnitActionId, 0) == cUnitActionBuild ||
            xsGetUnitProperty(unit, cUnitOrderId, 0) == cUnitOrderBuild);
}

bool openingActor(int unit = -1, bool reassign = false) {
    if (openingOwnedVillager(unit) == false || openingConstructing(unit)) {
        return (false);
    }
    return (reassign || (xsGetUnitProperty(unit, cUnitActionId, 0) == -1 && xsGetUnitTargetUnitId(unit) == -1));
}

bool openingHuntable(int unit = -1, int unitClass = -1) {
    return ((unitClass == cPreyAnimalClass || unitClass == cPredatorAnimalClass) &&
            xsGetUnitOwner(unit) == 0 && xsGetUnitAttributeHeld(unit, cAttributeFood) > 0);
}

bool openingInView(vector point = cInvalidVector, vector view = cInvalidVector) {
    float dx = xsVectorGetX(view) - xsVectorGetX(point);
    float dy = xsVectorGetY(view) - xsVectorGetY(point);
    return (dx >= -18.0 && dx <= 18.0 && dy >= -18.0 && dy <= 18.0);
}

bool openingCompletedBuilding(int unit = -1) {
    float required = xsGetUnitAttribute(unit, cTrainTime);
    float maximum = xsGetUnitAttribute(unit, cHitpoints);
    float buildPoints = xsGetUnitProperty(unit, cUnitBuildpoints, 0) + 0.01;
    float hitPoints = xsGetUnitProperty(unit, cUnitHitpoints, 0) + 0.01;
    return ((required > 0.0 && buildPoints >= required) || (maximum > 0.0 && hitPoints >= maximum));
}

bool openingFarmTarget(int unit = -1) {
    return (xsGetUnitOwner(unit) == 1 && openingInView(xsGetUnitPosition(unit), xsUnsyncGetViewPosition(1)) &&
            openingCompletedBuilding(unit));
}

bool openingResource(int unit = -1) {
    if (xsDoesUnitExist(unit) == false || xsUnsyncIsUnitVisible(unit, false, 1) == false) {
        return (false);
    }
    int unitClass = xsGetUnitClass(unit);
    int objectId = xsGetUnitObjectId(unit);
    int owner = xsGetUnitOwner(unit);
    return ((owner == 0 || owner == 1) &&
            (unitClass == cTreeClass || unitClass == cForageBushClass || unitClass == cLivestockClass ||
             unitClass == cGoldMine || unitClass == cStoneMineClass ||
             objectId == openingGoldMine || objectId == openingStoneMine || openingHuntable(unit, unitClass)));
}

int openingBuildingKind(int objectId = -1) {
    if (objectId == openingLumberCamp) { return (9); }
    if (objectId == openingMill) { return (10); }
    if (objectId == openingMiningCamp) { return (11); }
    if (objectId == openingHouse) { return (17); }
    if (objectId == openingBarracks) { return (18); }
    if (objectId == openingFarm) { return (19); }
    if (objectId == openingMarket) { return (27); }
    if (objectId == openingBlacksmith) { return (28); }
    if (objectId == openingArcheryRange) { return (29); }
    if (objectId == openingStable) { return (30); }
    return (0);
}

bool openingQueuedWorker(int actor = -1, int foundation = -1) {
    if (openingOwnedVillager(actor) == false) { return (false); }
    if (foundation == -1) { return (true); }
    return (foundation > 0 && xsDoesUnitExist(foundation) && xsGetUnitOwner(foundation) == 1 &&
            openingBuildingKind(xsGetUnitObjectId(foundation)) > 0 && openingCompletedBuilding(foundation) == false &&
            openingConstructing(actor) && xsGetUnitTargetUnitId(actor) == foundation);
}

bool openingOwnedUnit(int unit = -1) {
    return (unit >= 0 && xsDoesUnitExist(unit) && xsGetUnitOwner(unit) == 1);
}

bool openingRallyBuilding(int unit = -1) {
    if (openingOwnedUnit(unit) == false) { return (false); }
    int kind = xsGetUnitObjectId(unit);
    return ((kind == townCenterObject || kind == openingBarracks || kind == openingArcheryRange || kind == openingStable)
            && openingCompletedBuilding(unit));
}

void openingRallyOrder(int building = -1) {
    if (openingRallyBuilding(building) == false) {
        lastCode = 22;
        return;
    }
    int resource = xsArrayGetInt(requested, 0);
    vector view = xsUnsyncGetViewPosition(1);
    vector point = cInvalidVector;
    if (resource >= 0) {
        if (xsGetUnitObjectId(building) != townCenterObject || openingResource(resource) == false) {
            lastCode = 23;
            return;
        }
        point = xsGetUnitPosition(resource);
    } else {
        float x = xsArrayGetInt(requested, 1) / 1000.0;
        float y = xsArrayGetInt(requested, 2) / 1000.0;
        point = xsVectorSet(x, y, 0.0);
        if (resource != -1 || x < 1.0 || y < 1.0) {
            lastCode = 23;
            return;
        }
    }
    if (openingInView(point, view) == false) {
        lastCode = 23;
        return;
    }
    if (xsSetUnitGatherPoint(building, point, resource)) { lastCode = 21; }
    else { lastCode = 23; }
}

void openingWorkOnFoundation(int target = -1, int count = 0, bool reassign = false) {
    if (openingOwnedUnit(target) == false || openingBuildingKind(xsGetUnitObjectId(target)) == 0 ||
        openingCompletedBuilding(target)) {
        lastCode = 17;
        return;
    }
    if (count < 1 || count > 6) {
        return;
    }
    xsArrayResizeInt(selected, count);
    for (j = 0; < count) {
        int actor = xsArrayGetInt(requested, j);
        if (openingActor(actor, reassign) == false) {
            lastCode = 18;
            return;
        }
        for (k = 0; < j) {
            if (xsArrayGetInt(selected, k) == actor) {
                return;
            }
        }
        xsArraySetInt(selected, j, actor);
    }
    xsTaskUnits(selected, cActionTypeWork, xsGetUnitPosition(target), target, false, false, false, 0);
    lastCode = 16;
}

bool openingOwnedLivestock(int unit = -1) {
    return (openingOwnedUnit(unit) && xsGetUnitClass(unit) == cLivestockClass &&
            xsGetUnitProperty(unit, cUnitHitpoints, 0) > 0.0 && xsGetUnitAttributeHeld(unit, cAttributeFood) > 0);
}

int openingMilitaryBuilding(int objectId = -1) {
    if (objectId == openingMilitia || objectId == openingSpearman) { return (openingBarracks); }
    if (objectId == openingArcher) { return (openingArcheryRange); }
    if (objectId == openingKnight) { return (openingStable); }
    return (-1);
}

bool openingHerdDropoff(int unit = -1, vector point = cInvalidVector) {
    if (openingOwnedUnit(unit) == false) { return (false); }
    int objectId = xsGetUnitObjectId(unit);
    if ((objectId != townCenterObject && objectId != openingMill) || openingCompletedBuilding(unit) == false) {
        return (false);
    }
    vector center = xsGetUnitPosition(unit);
    float dx = xsVectorGetX(point) - xsVectorGetX(center);
    float dy = xsVectorGetY(point) - xsVectorGetY(center);
    return (dx >= -3.5 && dx <= 3.5 && dy >= -3.5 && dy <= 3.5);
}

void openingGroupMove(int verb = 0, int count = 0, int dropoff = -1) {
    if (count < 1 || count > 4) { return; }
    bool queued = (verb == openingQueueMove);
    bool stopping = (verb == openingWorkerStop);
    bool worker = (verb == openingWorkerMove || verb == openingWorkerReassignMove || stopping || queued);
    if (queued && count != 1) { return; }
    float x = xsArrayGetInt(requested, 4) / 1000.0;
    float y = xsArrayGetInt(requested, 5) / 1000.0;
    vector point = xsVectorSet(x, y, 0);
    if (stopping) { point = cInvalidVector; }
    else {
        if (x < 1.0 || y < 1.0) { return; }
        if (verb == 12 && dropoff >= 0) {
            if (openingHerdDropoff(dropoff, point) == false) { return; }
        } else if (openingInView(point, xsUnsyncGetViewPosition(1)) == false) {
            return;
        }
    }
    xsArrayResizeInt(selected, count);
    for (j = 0; < count) {
        int unit = xsArrayGetInt(requested, j);
        if (queued) {
            if (openingQueuedWorker(unit, xsArrayGetInt(requested, 1)) == false) {
                lastCode = 19;
                return;
            }
        } else if (worker) {
            if (openingOwnedVillager(unit) == false || (verb == openingWorkerMove && openingActor(unit) == false)) { return; }
        } else if (verb == 12) {
            if (openingOwnedLivestock(unit) == false) { return; }
        } else if (openingOwnedUnit(unit) == false || openingMilitaryBuilding(xsGetUnitObjectId(unit)) < 0 ||
                   xsGetUnitProperty(unit, cUnitHitpoints, 0) <= 0.0) {
            return;
        }
        for (k = 0; < j) {
            if (xsArrayGetInt(selected, k) == unit) { return; }
        }
        xsArraySetInt(selected, j, unit);
    }
    if (stopping) {
        xsTaskUnits(selected, cActionTypeStop, cInvalidVector, -1, false, false, false, 0);
        lastCode = 25;
    } else {
        xsTaskUnits(selected, cActionTypeMove, point, -1, queued, false, false, 0);
        lastCode = 13;
        if (queued) { lastCode = 26; }
        else if (worker) { lastCode = 24; }
    }
}

void openingTrainMilitary(int building = -1, int unit = -1) {
    int required = openingMilitaryBuilding(unit);
    if (required < 0 || openingOwnedUnit(building) == false || xsGetUnitObjectId(building) != required ||
        openingCompletedBuilding(building) == false || xsGetObjectAttribute(1, unit, cAvailableFlag) == 0 ||
        xsGetObjectAttribute(1, unit, cDisabledFlag) != 0) { return; }
    if (xsTrainObject(building, unit, 1)) { lastCode = 2; }
}

int openingScoutId() {
    if (openingOwnedUnit(currentScout)) {
        return (currentScout);
    }
    int startingScout = xsPlayerAttribute(1, cAttributeStartingScoutID);
    if (openingOwnedUnit(startingScout) &&
        xsGetUnitClass(startingScout) != cVillagerClass && xsGetUnitObjectId(startingScout) != townCenterObject) {
        currentScout = startingScout;
        return (currentScout);
    }
    scoutIds = xsGetPlayerUnitIds(1, cScoutCavalryClass, scoutIds);
    if (scoutIds >= 0 && xsArrayGetSize(scoutIds) > 0) {
        currentScout = xsArrayGetInt(scoutIds, 0);
        return (currentScout);
    }
    return (-1);
}

void openingMapOrder(int verb = 0, int target = 0, int count = 0) {
    lastCode = 6;
    if (verb == 4 && count == 0 && openingOwnedUnit(target) &&
        (xsGetUnitObjectId(target) == townCenterObject || target == openingScoutId())) {
        if (xsSetViewPosition(1, xsGetUnitPosition(target), 0)) {
            lastCode = 7;
        }
        return;
    }
    float x = xsArrayGetInt(requested, 1) / 1000.0;
    float y = xsArrayGetInt(requested, 2) / 1000.0;
    vector view = xsUnsyncGetViewPosition(1);
    float dx = x - xsVectorGetX(view);
    float dy = y - xsVectorGetY(view);
    if (x < 1 || y < 1 || dx < -18 || dx > 18 || dy < -18 || dy > 18) {
        return;
    }
    vector point = xsVectorSet(x, y, 0);
    if (verb == 4) {
        if (count == 0 && xsSetViewPosition(1, point, 0)) {
            lastCode = 7;
        }
        return;
    }
    if (verb == 9) {
        if (count == 0 && target >= 0 && target == openingScoutId()) {
            xsArrayResizeInt(selected, 1);
            xsArraySetInt(selected, 0, target);
            xsTaskUnits(selected, cActionTypeMove, point, -1, false, false, false, 0);
            lastCode = 13;
        }
        return;
    }
    if (count != 1 || openingBuildingKind(target) == 0) {
        return;
    }
    if ((openingBuildingKind(target) >= 27 || target == openingBarracks) &&
        (xsGetObjectAttribute(1, target, cAvailableFlag) == 0 ||
         xsGetObjectAttribute(1, target, cDisabledFlag) != 0)) {
        lastCode = 15;
        return;
    }
    int actor = xsArrayGetInt(requested, 0);
    bool queued = (verb == openingQueueBuild);
    if (queued) {
        if (openingQueuedWorker(actor, xsArrayGetInt(requested, 3)) == false) {
            lastCode = 19;
            return;
        }
    } else if (openingActor(actor, verb == 6) == false) {
        return;
    }
    if (lastWood < xsGetObjectAttribute(1, target, cWoodCost)) {
        lastCode = 8;
        return;
    }
    xsArrayResizeInt(selected, 1);
    xsArraySetInt(selected, 0, actor);
    // This game build exposes the native call as a statement, without a usable boolean result.
    xsBuildUnit(selected, target, point, cInvalidVector, queued, false);
    if (queued) { lastCode = 27; }
    else { lastCode = 4; }
}

void openingResearch(int center = -1, int tech = 101) {
    lastCode = 10;
    if (xsDoesUnitExist(center) == false || xsGetUnitOwner(center) != 1 ||
        xsGetUnitObjectId(center) != townCenterObject) {
        return;
    }
    int requiredAge = cDarkAge;
    if (tech == openingCastleTech) {
        requiredAge = cFeudalAge;
    }
    if (xsPlayerAttribute(1, cAttributeCurrentAge) != requiredAge ||
        xsGetTechState(tech, 1) != cTechStateReady) {
        lastCode = 11;
        return;
    }
    int foodCost = xsGetTechAttribute(1, tech, cTechCost, cAttributeFood);
    if (foodCost >= 0 && lastFood < foodCost) {
        lastCode = 12;
        return;
    }
    if (tech == openingCastleTech && lastGold < xsGetTechAttribute(1, tech, cTechCost, cAttributeGold)) {
        lastCode = 14;
        return;
    }
    if (xsInitiateResearch(center, tech)) {
        lastCode = 9;
    }
}

void openingEconomicResearch(int building = -1, int tech = -1) {
    lastCode = 10;
    int objectId = -1;
    if (tech == openingLoom || tech == openingWheelbarrow || tech == openingHandCart) {
        objectId = townCenterObject;
    } else if (tech == openingHorseCollar || tech == openingHeavyPlow || tech == openingCropRotation) {
        objectId = openingMill;
    } else if (tech == openingDoubleBitAxe || tech == openingBowSaw || tech == openingTwoManSaw) {
        objectId = openingLumberCamp;
    } else if (tech == openingGoldMining || tech == openingGoldShaftMining ||
               tech == openingStoneMining || tech == openingStoneShaftMining) {
        objectId = openingMiningCamp;
    }
    if (objectId < 0 || xsDoesUnitExist(building) == false || xsGetUnitOwner(building) != 1 ||
        xsGetUnitObjectId(building) != objectId) {
        return;
    }
    if (xsGetTechState(tech, 1) != cTechStateReady) {
        lastCode = 11;
        return;
    }
    if (xsInitiateResearch(building, tech)) {
        lastCode = 9;
    }
}

void openingRead() {
    if (xsOpenFile(openingCommandFile) == false) {
        return;
    }
    int magic = xsReadInt();
    int token = xsReadInt();
    int seq = xsReadInt();
    int verb = xsReadInt();
    int target = xsReadInt();
    int count = xsReadInt();
    for (i = 0; < 6) {
        xsArraySetInt(requested, i, xsReadInt());
    }
    int end = xsReadInt();
    xsCloseFile();
    if (magic != openingMagic || end != openingEnd || token <= 0) {
        return;
    }
    if (openingToken == 0 && seq == 0 && verb == 0) {
        openingToken = token;
        if (openingWritePlayer < 0) {
            xsChatData("[GVA XS] Opening connected");
        }
        return;
    }
    if (token != openingToken || seq <= lastSequence) {
        return;
    }
    lastSequence = seq;
    lastVerb = verb;
    lastTarget = target;
    lastFood = xsPlayerAttribute(1, cAttributeFood);
    lastGold = xsPlayerAttribute(1, cAttributeGold);
    lastWood = xsPlayerAttribute(1, cAttributeWood);
    lastStone = xsPlayerAttribute(1, cAttributeStone);
    lastCommandSecond = openingSecond;
    lastCode = 3;
    if (verb == 1 || verb == 5 || verb == openingQueueGather) {
        bool queued = (verb == openingQueueGather);
        bool farm = (xsDoesUnitExist(target) && xsGetUnitObjectId(target) == openingFarm);
        if (farm && (count != 1 || openingFarmTarget(target) == false)) {
            lastCode = 14;
            return;
        }
        if (farm == false && (count < 1 || count > 6 || openingResource(target) == false)) {
            return;
        }
        int foundation = -1;
        if (queued && count == 1) { foundation = xsArrayGetInt(requested, 1); }
        xsArrayResizeInt(selected, count);
        for (j = 0; < count) {
            int actor = xsArrayGetInt(requested, j);
            if (queued) {
                if (openingQueuedWorker(actor, foundation) == false) {
                    lastCode = 19;
                    return;
                }
            } else if (openingActor(actor, verb == 5) == false) {
                if (farm) {
                    lastCode = 15;
                }
                return;
            }
            for (k = 0; < j) {
                if (xsArrayGetInt(selected, k) == actor) {
                    return;
                }
            }
            xsArraySetInt(selected, j, actor);
        }
        xsTaskUnits(selected, cActionTypeWork, xsGetUnitPosition(target), target, queued, false, false, 0);
        if (queued) { lastCode = 20; }
        else { lastCode = 1; }
    } else if (verb == 2 && count == 0) {
        if (xsDoesUnitExist(target) == false || xsGetUnitOwner(target) != 1) {
            return;
        }
        if (xsGetUnitObjectId(target) != townCenterObject ||
            lastFood < xsGetObjectAttribute(1, villagerObject, cFoodCost)) {
            return;
        }
        if (xsTrainObject(target, villagerObject, 1)) {
            lastCode = 2;
        }
    } else if (verb == 3 || verb == 4 || verb == 6 || verb == 9 || verb == openingQueueBuild) {
        openingMapOrder(verb, target, count);
    } else if (verb == 8 && count == 0) {
        openingResearch(target, openingFeudalTech);
    } else if (verb == 10 && count == 0) {
        openingResearch(target, openingCastleTech);
    } else if (verb == 11 && count == 0) {
        openingEconomicResearch(target, xsArrayGetInt(requested, 0));
    } else if ((verb == 12 && target >= -1) || (verb == 14 && target == -1)) {
        openingGroupMove(verb, count, target);
    } else if (target == -1 && (verb == openingWorkerMove || verb == openingWorkerReassignMove ||
                               verb == openingWorkerStop || verb == openingQueueMove)) {
        openingGroupMove(verb, count);
    } else if (verb == 13 && count == 0) {
        openingTrainMilitary(target, xsArrayGetInt(requested, 0));
    } else if (verb == openingContinueBuild || verb == openingContinueBuildReassign) {
        openingWorkOnFoundation(target, count, verb == openingContinueBuildReassign);
    } else if (verb == openingSetRally && count == 0) {
        openingRallyOrder(target);
    }
}

void openingReadView() {
    if (xsOpenFile(openingViewFile) == false) {
        return;
    }
    int magic = xsReadInt();
    int token = xsReadInt();
    int requestId = xsReadInt();
    int target = xsReadInt();
    int end = xsReadInt();
    if (magic != openingMagic || end != openingEnd || token != openingToken || requestId <= wantedView) {
        xsCloseFile();
        return;
    }
    int count = 0;
    if (target == openingTrackedView) {
        count = xsReadInt();
        if (count < 1 || count > openingMaxTrackedResources) { xsCloseFile(); return; }
        xsArrayResizeInt(viewResources, count * 2);
        for (index = 0; < count) {
            int unit = xsReadInt();
            int stock = xsReadInt();
            if (unit < 0 || stock < 1 || stock > 4) { xsCloseFile(); return; }
            xsArraySetInt(viewResources, index * 2, unit);
            xsArraySetInt(viewResources, index * 2 + 1, stock);
        }
        if (xsReadInt() != openingEnd) { xsCloseFile(); return; }
    }
    xsCloseFile();
    wantedView = requestId;
    viewTarget = target;
    viewResourceCount = count;
}

void openingRow(int kind = 0, int id = 0, int type = 0, int action = 0, int target = 0,
                int wood = 0, int food = 0, vector point = cInvalidVector, int extra = 0) {
    xsWriteInt(openingMagic);
    xsWriteInt(openingToken);
    xsWriteInt(openingSecond);
    xsWriteInt(kind);
    xsWriteInt(id);
    xsWriteInt(type);
    xsWriteInt(action);
    xsWriteInt(target);
    xsWriteInt(wood);
    xsWriteInt(food);
    xsWriteInt(xsVectorGetX(point) * 1000.0);
    xsWriteInt(xsVectorGetY(point) * 1000.0);
    xsWriteInt(xsVectorGetZ(point) * 1000.0);
    xsWriteInt(extra);
    xsWriteInt(openingEnd);
    frameRows = frameRows + 1;
}

void openingUnit(int kind = 0, int unit = -1) {
    int action = xsGetUnitProperty(unit, cUnitActionId, 0);
    int order = xsGetUnitProperty(unit, cUnitOrderId, 0);
    openingRow(kind, unit, xsGetUnitObjectId(unit), action, xsGetUnitTargetUnitId(unit),
               xsGetUnitAttributeHeld(unit, cAttributeWood), xsGetUnitAttributeHeld(unit, cAttributeFood),
               xsGetUnitPosition(unit), order);
}

void openingMilitary(int objectId = -1) {
    openingRow(34, objectId, openingMilitaryBuilding(objectId),
               xsGetObjectAttribute(1, objectId, cAvailableFlag), xsGetObjectAttribute(1, objectId, cDisabledFlag),
               xsGetObjectAttribute(1, objectId, cWoodCost) * 1000.0,
               xsGetObjectAttribute(1, objectId, cFoodCost) * 1000.0,
               xsVectorSet(0, xsGetObjectAttribute(1, objectId, cGoldCost), xsGetObjectAttribute(1, objectId, cStoneCost)));
    militaryIds = xsGetPlayerUnitIds(1, objectId, militaryIds);
    if (militaryIds < 0) { return; }
    int n = xsArrayGetSize(militaryIds);
    for (i = 0; < n) {
        int unit = xsArrayGetInt(militaryIds, i);
        if (xsGetUnitProperty(unit, cUnitHitpoints, 0) > 0.0) { openingUnit(33, unit); }
    }
}

int openingAnimalState(int unit = -1) {
    if (xsGetUnitProperty(unit, cUnitHitpoints, 0) > 0.0) {
        return (1);
    }
    return (2);
}

void openingResourceDepletion() {
    openingRow(37, -1);
    for (index = 0; < viewResourceCount) {
        int unit = xsArrayGetInt(viewResources, index * 2);
        int stock = xsArrayGetInt(viewResources, index * 2 + 1);
        int attribute = cAttributeFood;
        if (stock == 2) { attribute = cAttributeWood; }
        else if (stock == 3) { attribute = cAttributeGold; }
        else if (stock == 4) { attribute = cAttributeStone; }
        if (xsDoesUnitExist(unit) == false) {
            openingRow(37, unit);
        } else if (xsUnsyncIsUnitVisible(unit, false, 1) && xsGetUnitAttributeHeld(unit, attribute) == 0.0) {
            int unitClass = xsGetUnitClass(unit);
            bool animal = (unitClass == cLivestockClass || unitClass == cPreyAnimalClass || unitClass == cPredatorAnimalClass);
            if (animal == false || openingAnimalState(unit) == 2) { openingRow(37, unit); }
        }
    }
}

void openingResourceRow(int unit = -1, int kind = 0, vector point = cInvalidVector) {
    if (kind == 12 || kind == 13) {
        openingRow(kind, unit, xsGetUnitObjectId(unit), 0, -1,
                   xsGetUnitAttributeHeld(unit, cAttributeGold), xsGetUnitAttributeHeld(unit, cAttributeStone), point);
    } else if (kind == 22) {
        int unitClass = xsGetUnitClass(unit);
        if (openingHuntable(unit, unitClass)) {
            openingRow(kind, unit, xsGetUnitObjectId(unit), openingAnimalState(unit), -1, 0,
                       xsGetUnitAttributeHeld(unit, cAttributeFood), point, unitClass);
        }
    } else {
        int lifeState = 0;
        if (kind == 5) { lifeState = openingAnimalState(unit); }
        openingRow(kind, unit, xsGetUnitObjectId(unit), lifeState, -1,
                   xsGetUnitAttributeHeld(unit, cAttributeWood), xsGetUnitAttributeHeld(unit, cAttributeFood), point);
    }
}

void openingResources(int ids = -1, int kind = 0, vector view = cInvalidVector) {
    if (ids < 0) {
        return;
    }
    int n = xsArrayGetSize(ids);
    for (i = 0; < n) {
        int unit = xsArrayGetInt(ids, i);
        vector p = xsGetUnitPosition(unit);
        if (openingInView(p, view) && xsUnsyncIsUnitVisible(unit, false, 1)) {
            openingResourceRow(unit, kind, p);
        }
    }
}

void openingScoutBerries(vector scoutPosition = cInvalidVector) {
    if (berryIds < 0) {
        return;
    }
    int published = 0;
    int count = xsArrayGetSize(berryIds);
    for (i = 0; < count) {
        int unit = xsArrayGetInt(berryIds, i);
        vector point = xsGetUnitPosition(unit);
        float dx = xsVectorGetX(point) - xsVectorGetX(scoutPosition);
        float dy = xsVectorGetY(point) - xsVectorGetY(scoutPosition);
        if (dx * dx + dy * dy <= 36.0 && xsUnsyncIsUnitVisible(unit, false, 1) &&
            xsGetUnitAttributeHeld(unit, cAttributeFood) > 0) {
            openingResourceRow(unit, 21, point);
            published = published + 1;
            if (published >= 12) {
                return;
            }
        }
    }
}

void openingFocusedResource(int unit = -1, vector view = cInvalidVector) {
    if (openingResource(unit) == false) {
        return;
    }
    vector point = xsGetUnitPosition(unit);
    if (openingInView(point, view) == false) {
        return;
    }
    int unitClass = xsGetUnitClass(unit);
    int objectId = xsGetUnitObjectId(unit);
    if (unitClass == cTreeClass) {
        openingResourceRow(unit, 3, point);
    } else if (unitClass == cForageBushClass) {
        openingResourceRow(unit, 4, point);
    } else if (unitClass == cLivestockClass) {
        openingResourceRow(unit, 5, point);
    } else if (openingHuntable(unit, unitClass)) {
        openingResourceRow(unit, 22, point);
    } else if (unitClass == cGoldMine || objectId == openingGoldMine) {
        openingResourceRow(unit, 12, point);
    } else if (unitClass == cStoneMineClass || objectId == openingStoneMine) {
        openingResourceRow(unit, 13, point);
    }
}

void openingBuilding(int unit = -1, int kind = 0) {
    openingRow(kind, unit, xsGetUnitObjectId(unit),
               xsGetUnitProperty(unit, cUnitBuildpoints, 0) * 1000.0,
               xsGetUnitAttribute(unit, cTrainTime) * 1000.0,
               xsGetUnitProperty(unit, cUnitHitpoints, 0) * 1000.0,
               xsGetUnitAttribute(unit, cHitpoints) * 1000.0,
               xsGetUnitPosition(unit));
}

void openingRallyPoint(int unit = -1) {
    vector point = xsGetUnitGatherPoint(unit);
    int valid = 0;
    if (xsVectorGetX(point) >= 0 || xsVectorGetY(point) >= 0 || xsVectorGetZ(point) >= 0) { valid = 1; }
    openingRow(35, unit, 0, valid, 0, 0, 0, point);
}

void openingRememberFoundation(int unit = -1) {
    if (openingOwnedUnit(unit) == false || openingCompletedBuilding(unit)) {
        return;
    }
    for (index = 0; < knownFoundationCount) {
        if (xsArrayGetInt(knownFoundations, index) == unit) {
            return;
        }
    }
    if (knownFoundationCount >= xsArrayGetSize(knownFoundations)) {
        xsArrayResizeInt(knownFoundations, knownFoundationCount + 1);
    }
    xsArraySetInt(knownFoundations, knownFoundationCount, unit);
    knownFoundationCount = knownFoundationCount + 1;
}

void openingKnownFoundations() {
    int kept = 0;
    for (index = 0; < knownFoundationCount) {
        int unit = xsArrayGetInt(knownFoundations, index);
        if (openingOwnedUnit(unit)) {
            int kind = openingBuildingKind(xsGetUnitObjectId(unit));
            if (kind > 0 && openingCompletedBuilding(unit) == false) {
                openingBuilding(unit, kind);
                xsArraySetInt(knownFoundations, kept, unit);
                kept = kept + 1;
            }
        }
    }
    knownFoundationCount = kept;
}

void openingBuildings(int ids = -1, int kind = 0, bool rallyView = false) {
    if (ids < 0) {
        return;
    }
    int n = xsArrayGetSize(ids);
    for (i = 0; < n) {
        int unit = xsArrayGetInt(ids, i);
        if (openingCompletedBuilding(unit)) {
            openingBuilding(unit, kind);
            if (rallyView) { openingRallyPoint(unit); }
        } else {
            openingRememberFoundation(unit);
        }
    }
}

void openingFoundation(int worker = -1) {
    if (openingConstructing(worker) == false) {
        return;
    }
    int unit = xsGetUnitTargetUnitId(worker);
    if (unit < 0 || xsGetUnitOwner(unit) != 1) {
        return;
    }
    int kind = openingBuildingKind(xsGetUnitObjectId(unit));
    if (kind > 0) {
        openingRememberFoundation(unit);
    }
}

void openingCost(int kind = 0, int objectId = 0) {
    openingRow(24, kind, objectId, xsGetObjectAttribute(1, objectId, cAvailableFlag),
               xsGetObjectAttribute(1, objectId, cDisabledFlag), xsGetObjectAttribute(1, objectId, cWoodCost) * 1000.0);
}

void openingTech(int tech = -1) {
    int state = xsGetTechState(tech, 1);
    if (state != cTechStateReady) {
        openingRow(31, tech, state, -1);
        return;
    }
    openingRow(31, tech, state, xsGetTechAttribute(1, tech, cTechResearchTime, 0), 0,
               xsGetTechAttribute(1, tech, cTechCost, cAttributeWood),
               xsGetTechAttribute(1, tech, cTechCost, cAttributeFood),
               xsVectorSet(0, xsGetTechAttribute(1, tech, cTechCost, cAttributeGold),
                           xsGetTechAttribute(1, tech, cTechCost, cAttributeStone)));
}

void openingSnapshot() {
    if (openingWritePlayer > 0) {
        xsSetContextPlayer(openingWritePlayer);
    }
    if (xsCreateFile(false) == false) {
        if (openingWritePlayer > 0) {
            xsSetContextPlayer(-1);
        }
        return;
    }
    frameRows = 0;
    int viewRequest = 0;
    int viewScope = 1;
    bool fullView = (wantedView > reportedView && viewTarget < 0);
    vector view = xsUnsyncGetViewPosition(1);
    float zoom = xsUnsyncGetZoom(1);
    openingRow(1, xsGetPlayerCivilization(1), zoom * 1000.0, xsPlayerAttribute(1, cAttributePopulation),
               xsPlayerAttribute(1, cAttributePopulationCap), xsPlayerAttribute(1, cAttributeWood),
               xsPlayerAttribute(1, cAttributeFood), view, xsPlayerAttribute(1, cAttributeVillagersCreatedTotal));
    openingRow(14, 0, 0, 0, 0, xsPlayerAttribute(1, cAttributeGold), xsPlayerAttribute(1, cAttributeStone));
    openingRow(16, xsPlayerAttribute(1, cAttributeCurrentAge), openingFeudalTech,
               xsGetTechState(openingFeudalTech, 1));
    openingRow(23, openingFarm, xsGetObjectAttribute(1, openingFarm, cAvailableFlag),
               xsGetObjectAttribute(1, openingFarm, cDisabledFlag));
    openingCost(9, openingLumberCamp);
    openingCost(10, openingMill);
    openingCost(11, openingMiningCamp);
    openingCost(17, openingHouse);
    openingCost(18, openingBarracks);
    openingCost(19, openingFarm);
    openingCost(27, openingMarket);
    openingCost(28, openingBlacksmith);
    openingCost(29, openingArcheryRange);
    openingCost(30, openingStable);
    openingRow(26, openingCastleTech, xsGetTechState(openingCastleTech, 1),
               xsGetTechAttribute(1, openingCastleTech, cTechResearchTime, 0), 0,
               xsGetTechAttribute(1, openingCastleTech, cTechCost, cAttributeFood),
               xsGetTechAttribute(1, openingCastleTech, cTechCost, cAttributeGold));
    openingRow(25, openingFeudalTech, villagerObject, xsGetTechAttribute(1, openingFeudalTech, cTechResearchTime, 0),
               0, xsGetTechAttribute(1, openingFeudalTech, cTechCost, cAttributeFood),
               xsGetObjectAttribute(1, villagerObject, cFoodCost) * 1000.0);
    openingTech(openingLoom);
    openingTech(openingWheelbarrow);
    openingTech(openingHandCart);
    openingTech(openingHorseCollar);
    openingTech(openingHeavyPlow);
    openingTech(openingCropRotation);
    openingTech(openingDoubleBitAxe);
    openingTech(openingBowSaw);
    openingTech(openingTwoManSaw);
    openingTech(openingGoldMining);
    openingTech(openingGoldShaftMining);
    openingTech(openingStoneMining);
    openingTech(openingStoneShaftMining);
    workerIds = xsGetPlayerUnitIds(1, cVillagerClass, workerIds);
    centerIds = xsGetPlayerUnitIds(1, townCenterObject, centerIds);
    lumberCamps = xsGetPlayerUnitIds(1, openingLumberCamp, lumberCamps);
    mills = xsGetPlayerUnitIds(1, openingMill, mills);
    miningCamps = xsGetPlayerUnitIds(1, openingMiningCamp, miningCamps);
    houses = xsGetPlayerUnitIds(1, openingHouse, houses);
    barracks = xsGetPlayerUnitIds(1, openingBarracks, barracks);
    farms = xsGetPlayerUnitIds(1, openingFarm, farms);
    markets = xsGetPlayerUnitIds(1, openingMarket, markets);
    blacksmiths = xsGetPlayerUnitIds(1, openingBlacksmith, blacksmiths);
    archeryRanges = xsGetPlayerUnitIds(1, openingArcheryRange, archeryRanges);
    stables = xsGetPlayerUnitIds(1, openingStable, stables);
    if (workerIds >= 0) {
        int workers = xsArrayGetSize(workerIds);
        for (i = 0; < workers) {
            int worker = xsArrayGetInt(workerIds, i);
            openingUnit(2, worker);
            openingRow(15, worker, 0, 0, xsGetUnitProperty(worker, cUnitTarget2Id, 0),
                       xsGetUnitAttributeHeld(worker, cAttributeGold), xsGetUnitAttributeHeld(worker, cAttributeStone));
            openingFoundation(worker);
        }
    }
    if (centerIds >= 0) {
        int centers = xsArrayGetSize(centerIds);
        for (j = 0; < centers) {
            int center = xsArrayGetInt(centerIds, j);
            openingUnit(6, center);
            if (fullView && openingCompletedBuilding(center)) { openingRallyPoint(center); }
        }
    }
    int scout = openingScoutId();
    if (scout >= 0) {
        openingUnit(20, scout);
        if (openingSecond >= nextScoutScan) {
            nextScoutScan = openingSecond + 3;
            openingScoutBerries(xsGetUnitPosition(scout));
        }
    }
    ownedHerds = xsGetPlayerUnitIds(1, cLivestockClass, ownedHerds);
    if (ownedHerds >= 0) {
        int animals = xsArrayGetSize(ownedHerds);
        for (i = 0; < animals) {
            int unit = xsArrayGetInt(ownedHerds, i);
            if (openingOwnedLivestock(unit)) { openingUnit(32, unit); }
        }
    }
    openingMilitary(openingMilitia);
    openingMilitary(openingSpearman);
    openingMilitary(openingArcher);
    openingMilitary(openingKnight);
    if (wantedView > reportedView) {
        viewRequest = wantedView;
        if (viewTarget < 0) {
            viewScope = 2;
            herds = xsGetPlayerUnitIds(0, cLivestockClass, herds);
            prey = xsGetPlayerUnitIds(0, cPreyAnimalClass, prey);
            predators = xsGetPlayerUnitIds(0, cPredatorAnimalClass, predators);
            openingResources(treeIds, 3, view);
            openingResources(berryIds, 4, view);
            openingResources(herds, 5, view);
            openingResources(ownedHerds, 5, view);
            openingResources(prey, 22, view);
            openingResources(predators, 22, view);
            openingResources(goldMines, 12, view);
            openingResources(stoneMines, 13, view);
            openingResourceDepletion();
        } else {
            viewScope = 3;
            openingFocusedResource(viewTarget, view);
        }
    }
    openingBuildings(lumberCamps, 9);
    openingBuildings(mills, 10);
    openingBuildings(miningCamps, 11);
    openingBuildings(houses, 17);
    openingBuildings(barracks, 18, fullView);
    openingBuildings(farms, 19);
    openingBuildings(markets, 27);
    openingBuildings(blacksmiths, 28);
    openingBuildings(archeryRanges, 29, fullView);
    openingBuildings(stables, 30, fullView);
    openingKnownFoundations();
    if (lastSequence > 0) {
        openingRow(7, lastSequence, lastVerb, lastCode, lastTarget, lastCommandSecond, lastFood,
                   xsVectorSet(lastWood, lastGold, lastStone));
    }
    openingRow(8, frameRows, viewRequest, viewScope);
    if (openingWritePlayer > 0) {
        xsSetContextPlayer(-1);
    }
    xsCloseFile();
    if (viewRequest > 0) {
        reportedView = viewRequest;
    }
}

void openingInitialize() {
    requested = xsArrayCreateInt(6, -1, "gva_opening_request");
    selected = xsArrayCreateInt(1, -1, "gva_opening_actors");
    knownFoundations = xsArrayCreateInt(1, -1, "gva_opening_foundations");
    viewResources = xsArrayCreateInt(1, -1, "gva_opening_view_resources");
    treeIds = xsGetPlayerUnitIds(0, cTreeClass);
    berryIds = xsGetPlayerUnitIds(0, cForageBushClass);
    goldMines = xsGetPlayerUnitIds(0, cGoldMine);
    stoneMines = xsGetPlayerUnitIds(0, cStoneMineClass);
}

void openingPoll() {
    openingSecond = xsGetGameTime();
    openingRead();
    if (openingToken > 0) {
        openingReadView();
        openingSnapshot();
    }
}
